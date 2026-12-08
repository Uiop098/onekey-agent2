"""Permission rules: allow / ask / deny per action, with glob patterns.

Config example:
  "permissions": [
    {"tool": "run",   "pattern": "git status*",    "action": "allow"},
    {"tool": "run",   "pattern": "python -m pytest*", "action": "allow"},
    {"tool": "run",   "pattern": "*rm *",           "action": "deny"},
    {"tool": "write", "pattern": "*.env",           "action": "deny"}
  ]
Last matching rule wins. `deny` rules apply in every mode. `allow` rules never
override read-only mode, and never match commands that chain other commands.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from typing import Iterable, List

ACTIONS = ("allow", "ask", "deny")
KINDS = ("write", "run", "mcp", "*")
_CHAINING = re.compile(r"[;&|`<>\n]|\$\(")


@dataclass(frozen=True)
class Rule:
    tool: str
    pattern: str
    action: str


def parse_rules(raw) -> List[Rule]:
    rules = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        tool, action = item.get("tool", "*"), item.get("action")
        pattern = str(item.get("pattern", "*"))
        if tool in KINDS and action in ACTIONS:
            rules.append(Rule(tool, pattern, action))
    return rules


class Policy:
    def __init__(self, rules: Iterable = ()):
        self.rules = parse_rules(rules) if rules and not isinstance(next(iter(rules), None), Rule) else list(rules)

    def _match(self, rule: Rule, kind: str, detail: str) -> bool:
        if rule.tool not in ("*", kind):
            return False
        if not fnmatch.fnmatchcase(detail, rule.pattern):
            return False
        if rule.action == "allow" and kind == "run" and _CHAINING.search(detail):
            return False
        return True

    def decide(self, mode: str, kind: str, detail: str) -> str:
        """Returns 'allow', 'ask' or 'deny'."""
        hit = None
        for rule in self.rules:
            if self._match(rule, kind, detail):
                hit = rule.action
        if hit == "deny":
            return "deny"
        if mode == "readonly":
            return "deny"
        if hit:
            return hit
        return "ask" if mode == "ask" else "allow"
