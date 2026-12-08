"""SQLite store: sessions (resumable), full-text recall across sessions, skill statistics."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import List, Optional

from . import config
from .llm import ToolCall


def encode_messages(messages) -> str:
    out = []
    for m in messages:
        if m["role"] == "assistant":
            m = dict(m, tool_calls=[{"id": t.id, "name": t.name, "args": t.args} for t in m["tool_calls"]])
        out.append(m)
    return json.dumps(out)


def decode_messages(raw: str) -> list:
    out = []
    for m in json.loads(raw):
        if m.get("role") == "assistant":
            m["tool_calls"] = [ToolCall(t["id"], t["name"], t["args"]) for t in m.get("tool_calls", [])]
        out.append(m)
    return out


class Store:
    def __init__(self, path=None):
        self.path = Path(path) if path else config.data_dir() / "onekey.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.fts = True
        self._init()

    def close(self):
        try:
            self.db.close()
        except sqlite3.Error:
            pass

    def _init(self):
        with self.lock:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions(
                    id INTEGER PRIMARY KEY, started REAL, updated REAL, cwd TEXT, title TEXT,
                    provider TEXT, model TEXT, state TEXT);
                CREATE TABLE IF NOT EXISTS skill_stats(
                    name TEXT PRIMARY KEY, loads INTEGER DEFAULT 0, last_used REAL, created REAL,
                    revisions INTEGER DEFAULT 0, created_by TEXT);
            """)
            try:
                self.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS recall USING fts5(text, sid UNINDEXED, role UNINDEXED, ts UNINDEXED)")
            except sqlite3.OperationalError:
                self.fts = False
                self.db.execute("CREATE TABLE IF NOT EXISTS recall(text TEXT, sid INTEGER, role TEXT, ts REAL)")
            self.db.commit()

    # -- sessions ----------------------------------------------------------
    def new_session(self, cwd, provider, model, title="") -> int:
        now = time.time()
        with self.lock:
            cur = self.db.execute("INSERT INTO sessions(started, updated, cwd, title, provider, model, state) VALUES(?,?,?,?,?,?,?)",
                                  (now, now, str(cwd), title, provider, model, "[]"))
            self.db.commit()
            return cur.lastrowid

    def save_messages(self, sid: int, messages, title: Optional[str] = None):
        with self.lock:
            self.db.execute("UPDATE sessions SET state=?, updated=?, title=COALESCE(NULLIF(?, ''), title) WHERE id=?",
                            (encode_messages(messages), time.time(), title or "", sid))
            self.db.commit()

    def load_messages(self, sid: int) -> list:
        with self.lock:
            row = self.db.execute("SELECT state FROM sessions WHERE id=?", (sid,)).fetchone()
        return decode_messages(row["state"]) if row else []

    def last_session(self, cwd) -> Optional[int]:
        with self.lock:
            row = self.db.execute("SELECT id FROM sessions WHERE cwd=? AND state != '[]' ORDER BY updated DESC LIMIT 1", (str(cwd),)).fetchone()
        return row["id"] if row else None

    def list_sessions(self, limit=15, cwd=None) -> List[dict]:
        q, args = "SELECT id, started, updated, cwd, title, provider, model FROM sessions WHERE state != '[]'", []
        if cwd:
            q += " AND cwd=?"; args.append(str(cwd))
        q += " ORDER BY updated DESC LIMIT ?"; args.append(limit)
        with self.lock:
            return [dict(r) for r in self.db.execute(q, args).fetchall()]

    # -- recall (cross-session search) ----------------------------------------
    def index(self, sid: int, role: str, text: str):
        text = (text or "").strip()
        if not text:
            return
        with self.lock:
            self.db.execute("INSERT INTO recall(text, sid, role, ts) VALUES(?,?,?,?)", (text[:2000], sid, role, time.time()))
            self.db.commit()

    def search(self, query: str, limit=8) -> List[dict]:
        words = re.findall(r"\w+", query.lower())[:8]
        if not words:
            return []
        with self.lock:
            rows = []
            if self.fts:
                for joiner in (" ", " OR "):
                    match = joiner.join(f'"{w}"' for w in words)
                    try:
                        rows = self.db.execute(
                            "SELECT r.text, r.sid, r.role, r.ts, s.title, s.cwd FROM recall r LEFT JOIN sessions s ON s.id = r.sid "
                            "WHERE recall MATCH ? ORDER BY rank LIMIT ?", (match, limit)).fetchall()
                    except sqlite3.OperationalError:
                        rows = []
                    if rows:
                        break
            else:
                like = " AND ".join("lower(r.text) LIKE ?" for _ in words)
                rows = self.db.execute(
                    f"SELECT r.text, r.sid, r.role, r.ts, s.title, s.cwd FROM recall r LEFT JOIN sessions s ON s.id = r.sid WHERE {like} "
                    "ORDER BY r.ts DESC LIMIT ?", [f"%{w}%" for w in words] + [limit]).fetchall()
        return [dict(r) for r in rows]

    # -- skill statistics ------------------------------------------------------
    def skill_event(self, name: str, event: str, created_by: str = "user"):
        now = time.time()
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO skill_stats(name, loads, last_used, created, revisions, created_by) VALUES(?,?,?,?,?,?)",
                            (name, 0, None, now, 0, created_by))
            if event == "load":
                self.db.execute("UPDATE skill_stats SET loads = loads + 1, last_used = ? WHERE name = ?", (now, name))
            elif event == "revise":
                self.db.execute("UPDATE skill_stats SET revisions = revisions + 1, last_used = COALESCE(last_used, ?) WHERE name = ?", (now, name))
            elif event == "delete":
                self.db.execute("DELETE FROM skill_stats WHERE name = ?", (name,))
            self.db.commit()

    def skill_stats(self) -> dict:
        with self.lock:
            return {r["name"]: dict(r) for r in self.db.execute("SELECT * FROM skill_stats").fetchall()}
