"""The agent's tools, confined to one project folder."""

from __future__ import annotations

import base64
import difflib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Callable, Optional

from .permissions import Policy

IGNORED_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache", "dist", "build"}
READ_TOOLS = {"list_dir", "read_file", "search"}      # safe to run in parallel; extras may add to this
MAX_READ_LINES = 500
MAX_SNAPSHOT_BYTES = 2_000_000
MAX_OUTPUT = 8000
SECRET_ENV = re.compile(r"(API_KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)", re.I)

DANGEROUS = [
    (r"\brm\s+(-\S+\s+)*-\S*[rf]\S*\s+(-\S+\s+)*(/|~|\$HOME|\*|\.\.?)(\s|$|/\s)", "recursive delete of a root, home or wildcard path"),
    (r"\bsudo\b", "sudo"),
    (r"\bmkfs", "formatting a disk"),
    (r"\bdd\s+if=", "raw disk copy"),
    (r":\(\)\s*\{", "fork bomb"),
    (r">\s*/dev/sd", "writing to a disk device"),
    (r"\b(shutdown|reboot|halt|poweroff)\b", "shutting down the machine"),
    (r"(curl|wget)[^|;&]*\|\s*(sudo\s+)?(sh|bash|zsh)", "piping a download into a shell"),
    (r"\bgit\s+push\b", "git push"),
    (r"\bgit\s+clean\s+\S*f", "git clean -f"),
    (r"\bchmod\s+-R\s+\S+\s+/(\s|$)", "recursive chmod on /"),
]

TOOL_SPECS = [
    {"name": "list_dir", "description": "List files and folders in a directory of the project.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string", "description": "Directory, default '.'"}}}},
    {"name": "read_file", "description": "Read a text file with line numbers. Use start_line/end_line for big files.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "start_line": {"type": "integer"},
                                                      "end_line": {"type": "integer"}}, "required": ["path"]}},
    {"name": "search", "description": "Regex search across project text files. Returns path:line:text.",
     "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}},
                    "required": ["pattern"]}},
    {"name": "write_file", "description": "Create or overwrite a file with the given full content.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                    "required": ["path", "content"]}},
    {"name": "edit_file", "description": "Replace one exact, unique occurrence of old with new in a file.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "old": {"type": "string"},
                                                      "new": {"type": "string"}}, "required": ["path", "old", "new"]}},
    {"name": "run_command", "description": "Run a shell command in the project folder (tests, builds, git status...).",
     "parameters": {"type": "object", "properties": {"command": {"type": "string"},
                                                      "timeout": {"type": "integer", "description": "seconds, default 60"}},
                    "required": ["command"]}},
    {"name": "finish", "description": "Call when the task is complete, with a short summary of what was done.",
     "parameters": {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}},
]


class ToolError(Exception):
    pass


def danger_reason(command: str) -> Optional[str]:
    for pattern, reason in DANGEROUS:
        if re.search(pattern, command):
            return reason
    return None


def clean_env(base=None) -> dict:
    env = dict(os.environ if base is None else base)
    return {k: v for k, v in env.items() if not (SECRET_ENV.search(k) or k.startswith("ONEKEY_"))}


class Sandbox:
    """mode: auto (act freely), ask (confirm writes and commands), readonly."""

    def __init__(self, root, mode="auto", approver: Optional[Callable] = None, command_timeout=60, rules=()):
        self.root = Path(root).resolve()
        self.mode = mode
        self.approver = approver
        self.command_timeout = command_timeout
        self.policy = Policy(rules)
        self.changed = set()
        self.commands = 0
        self.summary = ""
        self.last_diff = ""
        self.extra = {}                 # name -> (spec, fn, kind)
        self.read_hook = None           # fn(path) -> extra text to append to read results
        self.journal = []               # undo log: dicts with task, rel, existed, content
        self.task_no = 0

    # -- registry & undo ---------------------------------------------------
    def register(self, spec, fn, kind="other"):
        self.extra[spec["name"]] = (spec, fn, kind)

    def specs(self, allowed=None):
        specs = [t for t in TOOL_SPECS if allowed is None or t["name"] in allowed]
        specs += [spec for spec, _, _ in self.extra.values() if allowed is None or spec["name"] in allowed]
        return specs

    def kind_of(self, name):
        if name in READ_TOOLS:
            return "read"
        if name in self.extra:
            return self.extra[name][2]
        return {"write_file": "write", "edit_file": "write", "run_command": "run"}.get(name, "other")

    def begin_task(self):
        self.task_no += 1
        self.changed = set()
        return self.task_no

    def _snapshot(self, f: Path):
        rel = self.rel(f)
        if any(j["task"] == self.task_no and j["rel"] == rel for j in self.journal):
            return
        if f.exists():
            if f.stat().st_size > MAX_SNAPSHOT_BYTES:
                self.journal.append({"task": self.task_no, "rel": rel, "existed": True, "content": None})
            else:
                self.journal.append({"task": self.task_no, "rel": rel, "existed": True, "content": f.read_bytes()})
        else:
            self.journal.append({"task": self.task_no, "rel": rel, "existed": False, "content": None})

    def _record_diff(self, f: Path, new_text: str):
        old = ""
        for j in self.journal:
            if j["task"] == self.task_no and j["rel"] == self.rel(f) and j["content"] is not None:
                old = j["content"].decode("utf-8", "replace")
        lines = list(difflib.unified_diff(old.splitlines(), new_text.splitlines(), "before", "after", lineterm="", n=1))
        self.last_diff = "\n".join(lines[:60])

    def dump_journal(self, keep=5) -> dict:
        tasks = sorted({j["task"] for j in self.journal})[-keep:]
        entries = [dict(j, content=base64.b64encode(j["content"]).decode() if j["content"] is not None else None)
                   for j in self.journal if j["task"] in tasks]
        return {"root": str(self.root), "entries": entries}

    def load_journal(self, data: dict):
        if not isinstance(data, dict) or data.get("root") != str(self.root):
            return
        self.journal = [dict(e, content=base64.b64decode(e["content"]) if e.get("content") is not None else None)
                        for e in data.get("entries", []) if isinstance(e, dict) and {"task", "rel", "existed"} <= set(e)]
        self.task_no = max([j["task"] for j in self.journal], default=0)

    def diff_all(self) -> str:
        """Unified diff of everything the latest task changed, against the snapshots."""
        if not self.journal:
            return ""
        task = max(j["task"] for j in self.journal)
        out = []
        for j in [j for j in self.journal if j["task"] == task]:
            path = self.root / j["rel"]
            old = j["content"].decode("utf-8", "replace") if j["content"] is not None else ""
            try:
                new = path.read_text(encoding="utf-8") if path.exists() else ""
            except (OSError, UnicodeError):
                continue
            out += list(difflib.unified_diff(old.splitlines(), new.splitlines(), f"a/{j['rel']}", f"b/{j['rel']}", lineterm="", n=2))
        return "\n".join(out)

    def undo(self, task=None):
        """Restore files changed by a task (default: the latest). Returns list of messages."""
        task = task if task is not None else max((j["task"] for j in self.journal), default=None)
        if task is None:
            return []
        done = []
        for j in reversed([j for j in self.journal if j["task"] == task]):
            path = self.root / j["rel"]
            try:
                if j["existed"] and j["content"] is not None:
                    path.write_bytes(j["content"])
                    done.append(f"restored {j['rel']}")
                elif not j["existed"]:
                    if path.exists():
                        path.unlink()
                    done.append(f"removed {j['rel']}")
                else:
                    done.append(f"could not restore {j['rel']} (too large to snapshot)")
            except OSError as exc:
                done.append(f"could not restore {j['rel']}: {exc}")
        self.journal = [j for j in self.journal if j["task"] != task]
        return done

    # -- helpers ---------------------------------------------------------
    def resolve(self, raw) -> Path:
        raw = str(raw or ".")
        p = Path(raw) if os.path.isabs(raw) else self.root / raw
        real = p.resolve()
        if real != self.root and self.root not in real.parents:
            raise ToolError(f"'{raw}' is outside the project folder")
        return real

    def rel(self, p: Path) -> str:
        try:
            return str(p.relative_to(self.root)) or "."
        except ValueError:
            return str(p)

    def _allow(self, kind: str, detail: str):
        verdict = self.policy.decide(self.mode, kind, detail)
        if verdict == "deny":
            if self.mode == "readonly":
                raise ToolError("read-only mode: changes and commands are not allowed")
            raise ToolError("blocked by a permission rule")
        if verdict == "ask":
            answer = self.approver(kind, detail) if self.approver else "no"
            if answer == "always":
                self.mode = "auto"
            elif answer != "yes":
                raise ToolError("the user declined this action")

    # -- tools -----------------------------------------------------------
    def list_dir(self, path="."):
        d = self.resolve(path)
        if not d.is_dir():
            raise ToolError(f"not a directory: {path}")
        items = []
        for e in sorted(d.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            if e.name == ".git":
                continue
            items.append(e.name + ("/" if e.is_dir() else ""))
        more = f"\n... {len(items) - 200} more" if len(items) > 200 else ""
        return "\n".join(items[:200]) + more if items else "(empty)"

    def read_file(self, path, start_line=1, end_line=None):
        f = self.resolve(path)
        if not f.is_file():
            raise ToolError(f"no such file: {path}")
        if f.stat().st_size > 1_000_000:
            raise ToolError("file is larger than 1 MB; use search or a line range on a smaller file")
        raw = f.read_bytes()
        if b"\0" in raw[:2048]:
            raise ToolError("binary file")
        lines = raw.decode("utf-8", "replace").splitlines()
        start = max(1, int(start_line or 1))
        end = min(len(lines), int(end_line) if end_line else start + MAX_READ_LINES - 1, start + MAX_READ_LINES - 1)
        body = "\n".join(f"{i}\t{lines[i - 1]}" for i in range(start, end + 1))
        note = f"\n[showing lines {start}-{end} of {len(lines)}]" if end < len(lines) or start > 1 else ""
        extra = self.read_hook(f) if self.read_hook else ""
        return (body or "(empty file)") + note + (f"\n\n{extra}" if extra else "")

    def search(self, pattern, path="."):
        base = self.resolve(path)
        try:
            rx = re.compile(pattern)
        except re.error as exc:
            raise ToolError(f"bad regex: {exc}")
        hits = []
        for dirpath, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]
            for name in files:
                fp = Path(dirpath) / name
                try:
                    if fp.stat().st_size > 500_000:
                        continue
                    data = fp.read_bytes()
                    if b"\0" in data[:1024]:
                        continue
                    for n, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
                        if rx.search(line):
                            hits.append(f"{self.rel(fp)}:{n}:{line.strip()[:160]}")
                            if len(hits) >= 100:
                                return "\n".join(hits) + "\n[stopped at 100 matches]"
                except OSError:
                    continue
        return "\n".join(hits) or "no matches"

    def write_file(self, path, content):
        f = self.resolve(path)
        if ".git" in f.relative_to(self.root).parts:
            raise ToolError("refusing to modify .git")
        if f.is_dir():
            raise ToolError(f"{path} is a directory")
        self._allow("write", self.rel(f))
        self._snapshot(f)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content, encoding="utf-8")
        self._record_diff(f, content)
        self.changed.add(self.rel(f))
        return f"wrote {len(content.encode('utf-8'))} bytes ({content.count(chr(10)) + 1} lines) to {self.rel(f)}"

    def edit_file(self, path, old, new):
        f = self.resolve(path)
        if ".git" in f.relative_to(self.root).parts:
            raise ToolError("refusing to modify .git")
        if not f.is_file():
            raise ToolError(f"no such file: {path}")
        text = f.read_text(encoding="utf-8")
        count = text.count(old) if old else 0
        if count == 0:
            raise ToolError("old text not found; read the file again and copy it exactly")
        if count > 1:
            raise ToolError(f"old text appears {count} times; include more surrounding lines to make it unique")
        self._allow("write", self.rel(f))
        self._snapshot(f)
        updated = text.replace(old, new, 1)
        f.write_text(updated, encoding="utf-8")
        self._record_diff(f, updated)
        self.changed.add(self.rel(f))
        return f"edited {self.rel(f)}"

    def run_command(self, command, timeout=None):
        reason = danger_reason(command)
        if reason:
            raise ToolError(f"blocked for safety ({reason})")
        self._allow("run", command)
        limit = min(int(timeout or self.command_timeout), 600)
        self.commands += 1
        try:
            proc = subprocess.run(command, shell=True, cwd=str(self.root), env=clean_env(),
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                  errors="replace", timeout=limit)
        except subprocess.TimeoutExpired:
            raise ToolError(f"command timed out after {limit}s")
        out = (proc.stdout or "") + (proc.stderr or "")
        if len(out) > MAX_OUTPUT:
            out = out[:MAX_OUTPUT // 2] + "\n...[output trimmed]...\n" + out[-MAX_OUTPUT // 2:]
        return f"exit code {proc.returncode}\n{out}".rstrip()

    def finish(self, summary=""):
        self.summary = str(summary)
        return "ok"

    # -- dispatch --------------------------------------------------------
    def describe(self, name, args) -> str:
        if name in ("read_file", "write_file", "edit_file", "list_dir"):
            return str(args.get("path", "."))
        if name in self.extra:
            first = next(iter(args.values()), "") if args else ""
            return str(first)[:80]
        if name == "search":
            return f"/{args.get('pattern', '')}/"
        if name == "run_command":
            return str(args.get("command", ""))
        return ""

    def execute(self, name, args):
        """Returns (text, is_error). Never raises for tool-level problems."""
        self.last_diff = ""
        if name in self.extra:
            fn = self.extra[name][1]
        elif name in {t["name"] for t in TOOL_SPECS}:
            fn = getattr(self, name)
        else:
            return f"unknown tool '{name}'", True
        if "__error__" in args:
            return f"could not read arguments: {args['__error__']}", True
        try:
            return str(fn(**args)), False
        except ToolError as exc:
            return str(exc), True
        except TypeError as exc:
            return f"bad arguments for {name}: {exc}", True
        except (OSError, ValueError, UnicodeError) as exc:
            return f"{type(exc).__name__}: {exc}", True
