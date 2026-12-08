"""Custom slash commands: markdown files with a prompt template ($ARGUMENTS) and optional agent."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional

from . import config
from .memory import find_root
from .skills import parse_skill


@dataclass(frozen=True)
class Command:
    name: str
    description: str
    template: str
    agent: Optional[str] = None

    def render(self, arguments: str) -> str:
        return self.template.replace("$ARGUMENTS", arguments.strip())


def load_commands(workdir=".") -> Dict[str, Command]:
    found = {}
    for d in (config.config_path().parent / "commands", find_root(workdir) / ".onekey" / "commands"):
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.md")):
            try:
                meta, body = parse_skill(f.read_text(encoding="utf-8"))
            except (OSError, UnicodeError):
                continue
            name = f.stem.lower()
            if name.replace("-", "").replace("_", "").isalnum() and body.strip():
                found[name] = Command(name, meta.get("description", ""), body.strip(), meta.get("agent") or None)
    return found
