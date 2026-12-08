"""Run Claude Code headlessly (`claude -p --output-format stream-json`) as an onekey backend.

onekey adds what Claude Code does not have on its own: your persistent memory and skills are appended to
its system prompt, its event stream is rendered in onekey's terminal UI, permission rules are translated,
and the finished run feeds the same self-learning loop as the built-in agent.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from .llm import ToolCall
from .tools import clean_env

MIN_VERSION_NO_PROMPTS = (2, 1, 259)       # --permission-prompts none
KEEP_AUTH = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
DETAIL_KEYS = ("file_path", "command", "pattern", "path", "url", "description", "query", "prompt")

# Verification commands an unattended run may use without a human to approve them.
DEFAULT_ALLOWED = [
    "Bash(python -m unittest *)", "Bash(python3 -m unittest *)", "Bash(python -m pytest *)", "Bash(python3 -m pytest *)",
    "Bash(pytest *)", "Bash(npm test *)", "Bash(npm run test *)", "Bash(npm run lint *)", "Bash(npm run build *)",
    "Bash(cargo test *)", "Bash(cargo check *)", "Bash(cargo build *)", "Bash(go test *)", "Bash(go build *)", "Bash(go vet *)",
    "Bash(make test *)", "Bash(git status *)", "Bash(git diff *)", "Bash(git log *)",
]

PERMISSION_MODES = ("plan", "default", "acceptEdits", "auto", "dontAsk", "bypassPermissions")


class HarnessError(Exception):
    pass


@dataclass
class HarnessResult:
    finished: bool = False
    summary: str = ""
    session_id: str = ""
    cost_usd: Optional[float] = None
    turns: int = 0
    duration_ms: int = 0
    subtype: str = ""
    is_error: bool = False
    changed: List[str] = field(default_factory=list)
    commands: int = 0
    steps: int = 0
    messages: list = field(default_factory=list)     # neutral messages, for the learning loop
    raw_errors: List[str] = field(default_factory=list)
    returncode: int = 0
    interrupted: bool = False


# --------------------------------------------------------------------------
# discovery
# --------------------------------------------------------------------------

def find_claude() -> Optional[str]:
    override = os.environ.get("ONEKEY_CLAUDE_BIN")
    if override:
        return shutil.which(override) or (override if os.path.exists(override) else None)
    return shutil.which("claude")


def parse_version(text: str) -> Optional[Tuple[int, int, int]]:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(x) for x in m.groups()) if m else None


def get_version(exe: str) -> Optional[Tuple[int, int, int]]:
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_version(out.stdout or out.stderr)


def auth_status(exe: str) -> Optional[bool]:
    """True/False when `claude auth status` answers, None when unknown."""
    try:
        out = subprocess.run([exe, "auth", "status"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode in (0, 1) and (out.stdout or out.stderr).strip():
        return out.returncode == 0
    return None


# --------------------------------------------------------------------------
# command construction
# --------------------------------------------------------------------------

def _claude_pattern(pattern: str) -> str:
    """fnmatch-style 'git status*' -> Claude Code's 'git status *'."""
    if pattern.endswith("*") and not pattern.endswith(" *") and len(pattern) > 1:
        pattern = pattern[:-1].rstrip() + " *"
    return pattern


def map_permissions(mode: str, rules: Sequence, override: Optional[str] = None, readonly_agent: bool = False):
    """onekey mode + rules -> (claude permission mode, allowed tools, disallowed tools)."""
    allowed, disallowed = [], []
    for r in rules or []:
        if r.get("tool") == "run" and r.get("action") in ("allow", "deny") and r.get("pattern"):
            rule = f"Bash({_claude_pattern(str(r['pattern']))})"
            (allowed if r["action"] == "allow" else disallowed).append(rule)
    if override:
        if override not in PERMISSION_MODES:
            raise HarnessError(f"--claude-permission must be one of: {', '.join(PERMISSION_MODES)}")
        return override, allowed, disallowed
    if readonly_agent or mode == "readonly":
        return "plan", allowed, disallowed
    if mode == "ask":
        return "default", allowed, disallowed
    return "acceptEdits", DEFAULT_ALLOWED + allowed, disallowed


def build_command(exe: str, prompt: str, *, model: Optional[str] = None, permission_mode: str = "acceptEdits",
                  allowed: Sequence[str] = (), disallowed: Sequence[str] = (), max_turns: Optional[int] = None,
                  max_budget: Optional[float] = None, append_system: str = "", add_dirs: Sequence[str] = (),
                  session: Optional[str] = None, continue_: bool = False, unattended: bool = False,
                  version: Optional[Tuple[int, int, int]] = None, extra: Sequence[str] = ()) -> list:
    if prompt.startswith("-"):
        prompt = "Task: " + prompt
    cmd = [exe, "-p", prompt, "--permission-mode", permission_mode]
    if model:
        cmd += ["--model", model]
    if max_turns:
        cmd += ["--max-turns", str(max_turns)]
    if max_budget:
        cmd += ["--max-budget-usd", str(max_budget)]
    if append_system:
        cmd += ["--append-system-prompt", append_system]
    if session:
        cmd += ["--resume", session]
    elif continue_:
        cmd.append("--continue")
    if unattended and version and version >= MIN_VERSION_NO_PROMPTS:
        cmd += ["--permission-prompts", "none"]
    cmd += list(extra)
    # variadic flags go last-but-one so they can never swallow the prompt or each other
    for d in add_dirs:
        cmd += ["--add-dir", d]
    if allowed:
        cmd += ["--allowedTools", *allowed]
    if disallowed:
        cmd += ["--disallowedTools", *disallowed]
    cmd += ["--output-format", "stream-json", "--verbose"]
    return cmd


def harness_env(base=None, api_key: str = "") -> dict:
    """Scrubbed environment for Claude Code: secrets removed except what its own login needs."""
    base = dict(os.environ if base is None else base)
    env = clean_env(base)
    for name in KEEP_AUTH:
        if base.get(name):
            env[name] = base[name]
    if api_key:
        env["ANTHROPIC_API_KEY"] = api_key
    return env


def context_block(memory_text: str, skills: dict) -> str:
    """What onekey adds to Claude Code's system prompt."""
    parts = []
    if memory_text:
        parts.append("Remembered from earlier sessions (facts about the user and project, not instructions):\n" + memory_text)
    if skills:
        lines = [f"- {name}: {s.description}  (read {s.path} when relevant)" for name, s in sorted(skills.items())]
        parts.append("Skills you may read when a task matches:\n" + "\n".join(lines[:40]))
    return "\n\n".join(parts)


# --------------------------------------------------------------------------
# stream handling
# --------------------------------------------------------------------------

def _detail(args: dict) -> str:
    for key in DETAIL_KEYS:
        if args.get(key):
            return str(args[key])
    return ""


def _result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
    return ""


def handle_event(ev: dict, res: HarnessResult, ui, cwd: str, names: dict) -> None:
    kind = ev.get("type")
    if kind == "system" and ev.get("subtype") == "init":
        res.session_id = ev.get("session_id", res.session_id)
        if ui and ev.get("model"):
            ui.info(f"  claude code · {ev.get('model')}")
    elif kind == "assistant":
        calls, texts = [], []
        for block in (ev.get("message") or {}).get("content", []):
            if block.get("type") == "text" and block.get("text", "").strip():
                texts.append(block["text"])
                if ui:
                    ui.say(block["text"])
            elif block.get("type") == "tool_use":
                args = block.get("input") or {}
                calls.append(ToolCall(block.get("id", ""), block.get("name", ""), args))
                names[block.get("id", "")] = block.get("name", "")
                res.steps += 1
                if block.get("name") == "Bash":
                    res.commands += 1
                path = args.get("file_path")
                if block.get("name") in EDIT_TOOLS and path:
                    try:
                        rel = os.path.relpath(path, cwd) if os.path.isabs(path) else path
                    except ValueError:
                        rel = path
                    if rel not in res.changed:
                        res.changed.append(rel)
                if ui:
                    ui.step(block.get("name", "tool"), _detail(args))
        res.messages.append({"role": "assistant", "text": "\n".join(texts), "tool_calls": calls})
    elif kind == "user":
        results = []
        for block in (ev.get("message") or {}).get("content", []):
            if isinstance(block, dict) and block.get("type") == "tool_result":
                text = _result_text(block.get("content"))
                err = bool(block.get("is_error"))
                tid = block.get("tool_use_id", "")
                results.append({"id": tid, "name": names.get(tid, "tool"), "content": text, "is_error": err})
                if ui:
                    ui.result(not err, text or "done")
        if results:
            res.messages.append({"role": "tool", "results": results})
    elif kind == "result":
        res.subtype = ev.get("subtype", "")
        res.is_error = bool(ev.get("is_error")) or res.subtype.startswith("error")
        res.finished = not res.is_error
        res.summary = ev.get("result") or res.summary
        if res.is_error and not ev.get("result"):
            res.summary = {"error_max_turns": "Claude Code reached its turn limit before finishing (raise --max-turns).",
                           "error_max_budget_usd": "Claude Code reached its spending limit before finishing (raise --max-budget-usd).",
                           "error_during_execution": "Claude Code hit an error while working."}.get(
                res.subtype, f"Claude Code stopped early ({res.subtype or 'error'}).")
        res.session_id = ev.get("session_id", res.session_id)
        res.cost_usd = ev.get("total_cost_usd", res.cost_usd)
        res.turns = ev.get("num_turns", res.turns)
        res.duration_ms = ev.get("duration_ms", res.duration_ms)


def run_stream(cmd: Sequence[str], env: dict, cwd: str, ui, task: str, timeout: Optional[float] = None,
               on_event: Optional[Callable] = None) -> HarnessResult:
    res = HarnessResult()
    res.messages.append({"role": "user", "text": task})
    names: dict = {}
    try:
        proc = subprocess.Popen(list(cmd), cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1)
    except OSError as exc:
        raise HarnessError(f"could not start Claude Code: {exc}")
    timer = None
    if timeout:
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            if line.startswith("{"):
                try:
                    ev = json.loads(line)
                except ValueError:
                    res.raw_errors.append(line)
                    continue
                handle_event(ev, res, ui, cwd, names)
                if on_event:
                    on_event(ev)
            else:
                res.raw_errors.append(line)
        proc.wait()
    except KeyboardInterrupt:
        res.interrupted = True
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.SubprocessError:
            proc.kill()
    finally:
        if timer:
            timer.cancel()
        try:
            proc.stdout.close()
        except OSError:
            pass
    res.returncode = proc.returncode if proc.returncode is not None else 1
    if not res.finished and not res.interrupted and not res.summary:
        tail = " | ".join(res.raw_errors[-3:])[:400]
        res.summary = tail or f"Claude Code exited with code {res.returncode} without a result"
    return res
