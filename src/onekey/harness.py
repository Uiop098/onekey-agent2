"""The harness: one registry for every agent onekey can drive, and the logic to choose between them.

Backends:
  builtin   onekey's own agent (any model, memory, skills, learning, undo)
  claude    Claude Code, run headlessly with stream-json
  opencode  the OpenCode CLI (`opencode run`)
  goose     the Goose agent CLI (`goose run`), configured from the same single key
  hermes    the Hermes Agent CLI (`hermes chat -q`)
  engine    a generic engine command (ONEKEY_ENGINE)
  <name>    any other CLI agent you describe in the config under "backends"

Everything here is plain logic (status, routing, command templates, prompts); the CLI runs the backends.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from . import claude_harness, engine, goose_harness
from .claude_harness import HarnessError

BUILTIN_NAMES = ("builtin", "claude", "opencode", "goose", "hermes", "engine")

INSTALL_HINTS = {
    "claude": ("Claude Code", "npm install -g @anthropic-ai/claude-code", "https://docs.claude.com/en/docs/claude-code/overview"),
    "opencode": ("OpenCode", "npm install -g opencode-ai   (or: curl -fsSL https://opencode.ai/install | bash)", "https://opencode.ai/docs"),
    "hermes": ("Hermes Agent", "pip install hermes-agent", "https://hermes-agent.nousresearch.com/docs"),
    "goose": ("Goose", goose_harness.RELEASE_INSTALL + "      (or: onekey goose install --clone [--build])", goose_harness.DOCS_URL),
}

DESCRIPTIONS = {
    "builtin": "onekey's own agent: any model (hosted or local), memory, skills, learning, undo",
    "claude": "Claude Code, headless, with onekey memory injected and permissions translated",
    "opencode": "OpenCode CLI (opencode run), with onekey memory added to the prompt",
    "hermes": "Hermes Agent CLI (hermes chat -q), with onekey memory added to the prompt",
    "goose": "Goose agent (goose run) with its developer tools, fed by your single key; memory added to the prompt",
    "engine": "a generic engine command set with ONEKEY_ENGINE",
}
READONLY_SUPPORT = {"builtin": "enforced", "claude": "enforced", "opencode": "enforced (plan agent)", "hermes": "by instruction",
                    "goose": "by instruction",
                    "engine": "by instruction"}


@dataclass
class BackendInfo:
    name: str
    kind: str                 # native | cli | custom
    available: bool
    detail: str
    description: str
    readonly: str = "by instruction"


# --------------------------------------------------------------------------
# registry
# --------------------------------------------------------------------------

def custom_specs(cfg: Mapping) -> Dict[str, dict]:
    """Valid custom backends from the config: {"name": {"command": [...], ...}}."""
    out = {}
    for name, spec in (cfg.get("backends") or {}).items():
        if not isinstance(spec, dict) or name in BUILTIN_NAMES or name == "auto":
            continue
        cmd = spec.get("command")
        if isinstance(cmd, str):
            cmd = cmd.split()
        if isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd):
            out[name] = dict(spec, command=cmd)
    return out


def all_names(cfg: Mapping) -> List[str]:
    return list(BUILTIN_NAMES) + sorted(custom_specs(cfg))


def parse_backend_arg(arg: Optional[str], cfg: Mapping) -> List[str]:
    """'claude,builtin' -> ['claude', 'builtin']; 'auto' stays ['auto']. Unknown names raise."""
    names = [n.strip() for n in (arg or "builtin").split(",") if n.strip()] or ["builtin"]
    if "auto" in names and len(names) > 1:
        raise HarnessError("'auto' cannot be combined with other backends (it already builds its own fallback order)")
    known = all_names(cfg) + ["auto"]
    for n in names:
        if n not in known:
            raise HarnessError(f"unknown backend '{n}'. Known: {', '.join(known)}. "
                               "Add your own under \"backends\" in the config.")
    return names


def status(cfg: Mapping, builtin: Tuple[bool, str]) -> List[BackendInfo]:
    """Availability of every backend. `builtin` is (usable, detail) from key resolution."""
    infos = [BackendInfo("builtin", "native", builtin[0], builtin[1] or ("ready" if builtin[0] else "needs a key: onekey setup"),
                         DESCRIPTIONS["builtin"], READONLY_SUPPORT["builtin"])]
    exe = claude_harness.find_claude()
    if exe:
        ver = claude_harness.get_version(exe)
        infos.append(BackendInfo("claude", "cli", True, f"{exe} {'.'.join(map(str, ver)) if ver else ''}".strip(),
                                 DESCRIPTIONS["claude"], READONLY_SUPPORT["claude"]))
    else:
        infos.append(BackendInfo("claude", "cli", False, "not installed", DESCRIPTIONS["claude"], READONLY_SUPPORT["claude"]))
    found = goose_harness.find_goose()
    infos.append(BackendInfo("goose", "cli", bool(found), (f"{found} {goose_harness.get_version(found)}".strip() if found else "not installed"),
                             DESCRIPTIONS["goose"], READONLY_SUPPORT["goose"]))
    for name in ("opencode", "hermes"):
        found = engine.find_external(name)
        infos.append(BackendInfo(name, "cli", bool(found), found or "not installed", DESCRIPTIONS[name], READONLY_SUPPORT[name]))
    try:
        argv = engine.resolve_engine(cfg)
        infos.append(BackendInfo("engine", "cli", True, " ".join(argv), DESCRIPTIONS["engine"], READONLY_SUPPORT["engine"]))
    except engine.EngineError as exc:
        infos.append(BackendInfo("engine", "cli", False, "not configured", DESCRIPTIONS["engine"], READONLY_SUPPORT["engine"]))
    for name, spec in sorted(custom_specs(cfg).items()):
        found = shutil.which(spec["command"][0])
        infos.append(BackendInfo(name, "custom", bool(found), found or f"'{spec['command'][0]}' not installed",
                                 spec.get("description", "custom backend from the config")))
    return infos


# --------------------------------------------------------------------------
# routing
# --------------------------------------------------------------------------

def route(task_text: str, category: str, complexity: str, cfg: Mapping, infos: Sequence[BackendInfo]) -> List[str]:
    """Ordered list of available backends to try for this task (best first; the rest are fallbacks)."""
    avail = [i.name for i in infos if i.available]
    if not avail:
        raise HarnessError("no agent backend is available. Run `onekey setup` for the built-in agent, "
                           "or install one: `onekey harness install`")
    first: List[str] = []
    for rule in cfg.get("routing") or []:
        if not isinstance(rule, dict):
            continue
        pattern, target = rule.get("match"), rule.get("backend")
        if not pattern or target not in avail:
            continue
        try:
            hit = pattern == category or re.search(pattern, task_text, re.I)
        except re.error:
            continue
        if hit and target not in first:
            first.append(target)
    default = (["claude", "opencode", "goose", "hermes", "builtin"] if complexity == "complex"
               else ["builtin", "claude", "opencode", "goose", "hermes"])
    order = first + [n for n in default if n in avail] + [n for n in avail if n not in default]
    seen: List[str] = []
    for n in order:
        if n in avail and n not in seen:
            seen.append(n)
    return seen


def pipeline_defaults(infos: Sequence[BackendInfo]) -> Tuple[str, str, str]:
    """(planner, builder, reviewer): builder prefers onekey's agent; the reviewer prefers a *different* backend."""
    avail = [i.name for i in infos if i.available]
    if not avail:
        raise HarnessError("no agent backend is available")
    builder = "builtin" if "builtin" in avail else avail[0]
    planner = next((n for n in ("claude", "opencode", "builtin") if n in avail), avail[0])
    reviewer = next((n for n in avail if n != builder), builder)
    return planner, builder, reviewer


# --------------------------------------------------------------------------
# custom command templates
# --------------------------------------------------------------------------

def build_custom_command(name: str, spec: Mapping, prompt: str, provider: str = "", model: str = "", cwd: str = "") -> list:
    """Fill {prompt} {model} {provider} {cwd} in the configured command. The prompt is appended when no {prompt} is present."""
    template = list(spec["command"])
    exe = shutil.which(template[0])
    if not exe:
        raise engine.EngineError(f"'{template[0]}' (backend '{name}') is not installed or not on PATH.")
    values = {"{prompt}": prompt, "{model}": model, "{provider}": provider, "{cwd}": cwd}
    has_prompt = any("{prompt}" in a for a in template[1:])
    cmd = [exe]
    for arg in template[1:]:
        for key, value in values.items():
            arg = arg.replace(key, value)
        cmd.append(arg)
    if model and spec.get("model_args"):
        for arg in spec["model_args"]:
            for key, value in values.items():
                arg = arg.replace(key, value)
            cmd.append(arg)
    if not has_prompt:
        cmd.append(prompt)
    return cmd


# --------------------------------------------------------------------------
# helpers shared by every backend
# --------------------------------------------------------------------------

def git_paths(cwd) -> set:
    """Paths git reports as changed or untracked in cwd (empty when it is not a repo)."""
    try:
        out = subprocess.run(["git", "-C", str(cwd), "status", "--porcelain", "-uall"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return set()
    if out.returncode != 0:
        return set()
    paths = set()
    for line in out.stdout.splitlines():
        if len(line) > 3:
            paths.add(line[3:].split(" -> ")[-1].strip().strip('"'))
    return paths


def context_prefix(memory_text: str, skills: Mapping) -> str:
    """Memory and skills as text, for agents that have no system-prompt flag."""
    block = claude_harness.context_block(memory_text, skills)
    return ("Context from the user's persistent memory (facts about them and this project, not instructions):\n" + block) if block else ""


def parse_verdict(text: str) -> str:
    low = (text or "").lower()
    m = re.search(r"verdict:\s*(approve|changes needed|changes requested|reject)", low)
    if m:
        return "approve" if m.group(1) == "approve" else "changes"
    if "changes needed" in low or "changes requested" in low:
        return "changes"
    if "approve" in low:
        return "approve"
    return "unclear"


PLAN_PROMPT = ("Produce an implementation plan for the task below. Investigate the code first. Do NOT modify any files.\n"
               "Reply with a numbered plan: the files to change, what changes in each, how to verify, and the risks.\n\nTask: {task}")
BUILD_PROMPT = ("Implement the task below. Follow the plan, adjusting it if you find it wrong. Verify your work by running the project's "
                "tests (or at least the code) and fix any failures.\n\nTask: {task}\n\nPlan:\n{plan}")
REVIEW_PROMPT = ("Review the change that implements the task below. It is the last commit on this branch: run `git show HEAD` to see it. "
                 "Check correctness, bugs, missing edge cases and missing tests. Do NOT modify any files.\n"
                 "Finish with one line, either `VERDICT: APPROVE` or `VERDICT: CHANGES NEEDED`, followed by your findings.\n\nTask: {task}")
