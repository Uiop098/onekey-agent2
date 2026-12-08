"""Skills: reusable procedures stored as SKILL.md files (agentskills-style frontmatter).

The agent sees only each skill's name and description; it loads the full text on demand
(progressive disclosure). It can create and refine skills; usage is tracked so unused
ones can be reviewed and archived.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from . import config
from .memory import _INJECTION, _SECRET, find_root

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MAX_BODY = 8000
MAX_DESC = 200


@dataclass
class Skill:
    name: str
    description: str
    body: str
    path: Path
    source: str          # user | project | compat

    @property
    def writable(self) -> bool:
        return self.source == "user"


def parse_skill(text: str):
    """Returns (meta dict, body)."""
    meta, body = {}, text
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            for line in text[3:end].strip().splitlines():
                key, sep, value = line.partition(":")
                if sep:
                    meta[key.strip().lower()] = value.strip().strip("\"'")
            body = text[end + 4:].lstrip("\n")
    return meta, body


def render_skill(name: str, description: str, body: str, created_by: str = "agent") -> str:
    return f"---\nname: {name}\ndescription: {description}\ncreated_by: {created_by}\n---\n\n{body.strip()}\n"


def check_skill(name: str, description: str, body: str) -> Optional[str]:
    if not NAME_RE.match(name):
        return "name must be lowercase letters, digits and hyphens (max 64)"
    if not description.strip() or len(description) > MAX_DESC or "\n" in description:
        return f"description must be one line, 1-{MAX_DESC} characters"
    if not body.strip() or len(body) > MAX_BODY:
        return f"body must be 1-{MAX_BODY} characters"
    for text in (description, body):
        if _SECRET.search(text):
            return "contains something that looks like a secret"
        if _INJECTION.search(text):
            return "contains text that looks like an instruction aimed at the assistant"
    return None


class SkillBook:
    def __init__(self, workdir=".", store=None, base: Optional[Path] = None):
        self.root = find_root(workdir)
        self.store = store
        self.base = Path(base) if base else config.data_dir()
        self.user_dir = self.base / "skills"
        self.archive_dir = self.base / "skills-archive"

    def _dirs(self):
        home = Path.home()
        return [
            (home / ".hermes" / "skills", "compat"),
            (home / ".config" / "opencode" / "skills", "compat"),
            (self.root / ".opencode" / "skills", "compat"),
            (self.user_dir, "user"),
            (self.root / ".onekey" / "skills", "project"),
        ]

    def discover(self) -> Dict[str, Skill]:
        found: Dict[str, Skill] = {}
        for base, source in self._dirs():
            if not base.is_dir():
                continue
            for dirpath, dirs, files in os.walk(base):
                depth = len(Path(dirpath).relative_to(base).parts)
                if depth > 3:
                    dirs[:] = []
                    continue
                if "SKILL.md" in files:
                    path = Path(dirpath) / "SKILL.md"
                    try:
                        meta, body = parse_skill(path.read_text(encoding="utf-8"))
                    except (OSError, UnicodeError):
                        continue
                    name = meta.get("name") or path.parent.name
                    if NAME_RE.match(name) and meta.get("description"):
                        found[name] = Skill(name, meta["description"][:MAX_DESC], body, path, source)
                    dirs[:] = []
        return found

    def index_block(self, limit=3000) -> str:
        skills = self.discover()
        if not skills:
            return ""
        lines, used = [], 0
        for name in sorted(skills):
            line = f"- {name}: {skills[name].description}"
            if used + len(line) > limit:
                lines.append("- ... (more skills; use skill_list)")
                break
            lines.append(line)
            used += len(line) + 1
        return "\n".join(lines)

    def load(self, name: str) -> str:
        skill = self.discover().get(name)
        if not skill:
            raise ValueError(f"no skill named '{name}'")
        if self.store:
            self.store.skill_event(name, "load", "user")
        return f"Skill '{name}' ({skill.source}):\n\n{skill.body.strip()}"

    def save(self, name: str, description: str, body: str, created_by: str = "agent") -> str:
        reason = check_skill(name, description, body)
        if reason:
            raise ValueError(f"not saved: {reason}")
        path = self.user_dir / name / "SKILL.md"
        existed = path.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".skill-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(render_skill(name, description.strip(), body, created_by))
        os.replace(tmp, path)
        if self.store:
            self.store.skill_event(name, "revise" if existed else "create", created_by)
        return f"{'updated' if existed else 'created'} skill '{name}'"

    def patch(self, name: str, old: str, new: str) -> str:
        skill = self.discover().get(name)
        if not skill:
            raise ValueError(f"no skill named '{name}'")
        if not skill.writable:
            raise ValueError(f"'{name}' is a {skill.source} skill and is read-only; save a new skill instead")
        if skill.body.count(old) != 1:
            raise ValueError("old text must appear exactly once in the skill")
        return self.save(name, skill.description, skill.body.replace(old, new, 1),
                         "agent")

    def archive(self, name: str) -> str:
        skill = self.discover().get(name)
        if not skill or not skill.writable:
            raise ValueError(f"no archivable skill named '{name}'")
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        dest = self.archive_dir / f"{name}-{int(time.time())}"
        shutil.move(str(skill.path.parent), str(dest))
        if self.store:
            self.store.skill_event(name, "delete")
        return f"archived '{name}' to {dest}"

    def report(self, stale_days: int = 60) -> List[dict]:
        """One row per skill with usage, for `onekey skills`."""
        stats = self.store.skill_stats() if self.store else {}
        now, rows = time.time(), []
        for name, skill in sorted(self.discover().items()):
            st = stats.get(name, {})
            last = st.get("last_used") or st.get("created") or (skill.path.stat().st_mtime if skill.path.exists() else now)
            idle_days = int((now - last) / 86400)
            rows.append({"name": name, "source": skill.source, "description": skill.description,
                         "loads": st.get("loads", 0), "revisions": st.get("revisions", 0),
                         "idle_days": idle_days, "stale": skill.writable and idle_days >= stale_days})
        return rows
