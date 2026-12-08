"""Agent definitions: build (full access), plan (read-only), explore (research subagent), plus custom ones."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

from . import config
from .memory import find_root
from .skills import parse_skill


@dataclass(frozen=True)
class AgentDef:
    name: str
    description: str
    mode: str = "primary"            # primary | subagent
    prompt: str = ""
    readonly: bool = False
    tools: Optional[frozenset] = None  # explicit allow-list; None = everything the mode allows
    model: Optional[str] = None


BUILTIN: Dict[str, AgentDef] = {
    "build": AgentDef("build", "Default agent: reads, edits, runs commands and verifies."),
    "plan": AgentDef(
        "plan", "Read-only agent: investigates and produces a concrete plan without changing anything.",
        prompt="You are in PLAN mode. Investigate thoroughly, then give a concrete, ordered plan: which files change, "
               "what each change is, how to verify, and the risks. You cannot modify files or run commands.",
        readonly=True),
    "explore": AgentDef(
        "explore", "Research subagent: searches and reads code, then reports findings.", mode="subagent",
        prompt="You are a research subagent. Answer the question you were given thoroughly but concisely, citing file "
               "paths and line numbers. Do not speculate beyond what you read.",
        readonly=True, tools=frozenset({"list_dir", "read_file", "search"})),
}


def _dirs(workdir):
    root = find_root(workdir)
    return [config.config_path().parent / "agents", root / ".onekey" / "agents"]


def load_agents(workdir=".") -> Dict[str, AgentDef]:
    """Built-ins plus markdown agents from ~/.config/onekey/agents and <project>/.onekey/agents."""
    agents = dict(BUILTIN)
    for d in _dirs(workdir):
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.md")):
            try:
                meta, body = parse_skill(f.read_text(encoding="utf-8"))
            except (OSError, UnicodeError):
                continue
            name = f.stem.lower()
            if not name.replace("-", "").replace("_", "").isalnum():
                continue
            mode = meta.get("mode", "primary")
            tools = frozenset(t.strip() for t in meta["tools"].split(",") if t.strip()) if meta.get("tools") else None
            agents[name] = AgentDef(
                name, meta.get("description", f"Custom agent {name}"),
                mode if mode in ("primary", "subagent") else "primary",
                body.strip(), meta.get("readonly", "").lower() in ("true", "yes", "1"), tools, meta.get("model") or None)
    return agents
