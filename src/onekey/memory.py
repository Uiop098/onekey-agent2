"""Persistent memory in plain Markdown files (user profile, global notes, project notes)."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import List, Optional

from . import config

LIMITS = {"user": 2000, "global": 4000, "project": 4000}
TITLES = {"user": "About the user", "global": "Notes", "project": "Notes about this project"}
MAX_ENTRY = 300

_SECRET = re.compile(
    r"(sk-[A-Za-z0-9_\-]{16,}|AIza[0-9A-Za-z_\-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abp]-[A-Za-z0-9\-]{10,}"
    r"|AKIA[0-9A-Z]{12,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|(?i:api[_-]?key|password|secret|token)\s*[:=]\s*\S{8,})")
_INJECTION = re.compile(
    r"(ignore|disregard|forget)\s+(all\s+|any\s+)?(the\s+)?(previous|prior|above|earlier|system)|"
    r"system prompt|you (must|should) (always|never) (run|execute|send|upload)|"
    r"(curl|wget)[^\n]*\|\s*(sudo\s+)?(sh|bash)|exfiltrat|base64\s+-d|reveal (your|the) (key|secret)", re.I)


def find_root(workdir) -> Path:
    here = Path(workdir).resolve()
    for p in [here, *here.parents]:
        if (p / ".git").exists():
            return p
    return here


def canonical_root(workdir) -> Path:
    """Like find_root, but a git worktree maps back to its main repository, so a project keeps
    one memory no matter which checkout (or background-job worktree) the agent works in."""
    root = find_root(workdir)
    git = root / ".git"
    if git.is_file():
        try:
            text = git.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return root
        if text.startswith("gitdir:"):
            parts = Path(text[len("gitdir:"):].strip()).parts
            if "worktrees" in parts:
                idx = len(parts) - 1 - parts[::-1].index("worktrees")
                common = Path(*parts[:idx])
                if common.name == ".git":
                    return common.parent
    return root


def check_text(text: str) -> Optional[str]:
    """Returns a reason to refuse, or None when the text is fine to remember."""
    if not text.strip():
        return "empty"
    if len(text) > MAX_ENTRY:
        return f"too long ({len(text)} chars, max {MAX_ENTRY}); make it a short fact"
    if _SECRET.search(text):
        return "looks like it contains a secret or credential"
    if _INJECTION.search(text):
        return "looks like an instruction aimed at the assistant, not a fact"
    return None


class Memory:
    def __init__(self, workdir=".", base: Optional[Path] = None):
        self.root = find_root(workdir)
        self.key_root = canonical_root(workdir)
        self.base = Path(base) if base else config.data_dir()

    def path(self, scope: str) -> Path:
        if scope == "user":
            return self.base / "memory" / "USER.md"
        if scope == "global":
            return self.base / "memory" / "MEMORY.md"
        if scope == "project":
            key = hashlib.sha1(str(self.key_root).encode()).hexdigest()[:12]
            return self.base / "projects" / key / "MEMORY.md"
        raise ValueError(f"unknown scope '{scope}' (use user, global or project)")

    def read(self, scope: str) -> List[str]:
        try:
            lines = self.path(scope).read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        return [l[2:].strip() for l in lines if l.startswith("- ") and l[2:].strip()]

    def _write(self, scope: str, entries: List[str]):
        p = self.path(scope)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".mem-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"# {TITLES[scope]}\n\n" + "\n".join(f"- {e}" for e in entries) + ("\n" if entries else ""))
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)

    @staticmethod
    def _norm(text: str) -> str:
        return re.sub(r"\W+", " ", text.lower()).strip()

    def add(self, scope: str, text: str) -> str:
        text = " ".join(text.split())
        reason = check_text(text)
        if reason:
            raise ValueError(f"not saved: {reason}")
        entries = self.read(scope)
        if any(self._norm(e) == self._norm(text) for e in entries):
            return "already remembered"
        used = sum(len(e) + 3 for e in entries)
        if used + len(text) + 3 > LIMITS[scope]:
            raise ValueError(f"not saved: {scope} memory is full ({used}/{LIMITS[scope]} chars); "
                             "replace or remove older entries first")
        self._write(scope, entries + [text])
        return f"remembered ({scope})"

    def replace(self, scope: str, old: str, new: str) -> str:
        new = " ".join(new.split())
        reason = check_text(new)
        if reason:
            raise ValueError(f"not saved: {reason}")
        entries = self.read(scope)
        hits = [i for i, e in enumerate(entries) if old.lower() in e.lower()]
        if len(hits) != 1:
            raise ValueError("no entry matches" if not hits else f"{len(hits)} entries match; be more specific")
        entries[hits[0]] = new
        self._write(scope, entries)
        return f"updated ({scope})"

    def remove(self, scope: str, text: str) -> str:
        entries = self.read(scope)
        hits = [i for i, e in enumerate(entries) if text.lower() in e.lower()]
        if len(hits) != 1:
            raise ValueError("no entry matches" if not hits else f"{len(hits)} entries match; be more specific")
        removed = entries.pop(hits[0])
        self._write(scope, entries)
        return f"forgot: {removed}"

    def clear(self, scope: str):
        self._write(scope, [])

    def render(self) -> str:
        parts = []
        for scope in ("user", "global", "project"):
            entries = self.read(scope)
            if entries:
                parts.append(f"{TITLES[scope]}:\n" + "\n".join(f"- {e}" for e in entries))
        return "\n\n".join(parts)
