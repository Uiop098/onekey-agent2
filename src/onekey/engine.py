"""Launch the agent engine as a subprocess.

The engine is any executable that accepts:

    <engine> run --provider P --model M [--with-builtin X] [-n NAME [-r] | --no-session] -t PROMPT

It is configured once (ONEKEY_ENGINE or `onekey setup --engine`). The API key is
handed over through the environment, never on the command line.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from typing import Mapping, Optional, Sequence

from .providers import Credentials

DEFAULT_TOOLS = ("developer",)


class EngineError(Exception):
    pass


def resolve_engine(cfg: Mapping, env: Optional[Mapping[str, str]] = None) -> list:
    env = os.environ if env is None else env
    raw = env.get("ONEKEY_ENGINE") or cfg.get("engine")
    if not raw:
        raise EngineError(
            "No agent engine configured. Set ONEKEY_ENGINE to the command that "
            "launches it, or run `onekey setup --engine <command>`."
        )
    argv = shlex.split(raw)
    if not argv:
        raise EngineError("The engine command is empty.")
    exe = shutil.which(argv[0])
    if exe is None:
        raise EngineError(f"Engine executable not found: {argv[0]}")
    argv[0] = exe
    return argv


def build_command(
    engine_argv: Sequence[str],
    creds: Credentials,
    prompt: str,
    *,
    session: Optional[str] = None,
    resume: bool = False,
    tools: Sequence[str] = DEFAULT_TOOLS,
    extra_args: Sequence[str] = (),
) -> list:
    cmd = list(engine_argv) + [
        "run",
        "--provider", creds.provider,
        "--model", creds.model,
    ]
    if tools:
        cmd += ["--with-builtin", ",".join(tools)]
    if session:
        cmd += ["-n", session]
        if resume:
            cmd.append("-r")
    else:
        cmd.append("--no-session")
    cmd += list(extra_args)
    cmd += ["-t", prompt]
    return cmd


def build_env(
    base: Mapping[str, str], creds: Optional[Credentials], extra: Optional[Mapping] = None
) -> dict:
    env = dict(base)
    env.pop("ONEKEY_API_KEY", None)
    if creds is not None and creds.api_key:
        env[creds.key_env] = creds.api_key
    for name, value in (extra or {}).items():
        env[str(name)] = str(value)
    return env


def run(
    cmd: Sequence[str],
    env: Mapping[str, str],
    cwd: str,
    timeout: Optional[float] = None,
) -> int:
    """Run the engine with its output streaming straight to the terminal."""
    try:
        return subprocess.run(list(cmd), cwd=cwd, env=dict(env), timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        return 124
    except KeyboardInterrupt:
        return 130
    except FileNotFoundError as exc:
        raise EngineError(f"Could not start the engine: {exc}") from exc


def display(cmd: Sequence[str], creds: Optional[Credentials], masked_key: str) -> str:
    """A printable version of a run (the key is masked)."""
    prefix = f"{creds.key_env}={shlex.quote(masked_key)} " if creds is not None and creds.api_key else ""
    return prefix + " ".join(shlex.quote(part) for part in cmd)


def run_capture(cmd: Sequence[str], env: Mapping[str, str], cwd: str, on_line=None, timeout: Optional[float] = None,
                keep: int = 80):
    """Run a command, streaming each output line to on_line and keeping the last `keep` lines.
    Returns (returncode, tail_lines)."""
    import collections
    import threading
    tail = collections.deque(maxlen=keep)
    try:
        proc = subprocess.Popen(list(cmd), cwd=cwd, env=dict(env), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace", bufsize=1)
    except OSError as exc:
        raise EngineError(f"Could not start the agent: {exc}") from exc
    timer = None
    if timeout:
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
    interrupted = False
    try:
        for line in proc.stdout:
            line = line.rstrip("\n")
            tail.append(line)
            if on_line:
                on_line(line)
        proc.wait()
    except KeyboardInterrupt:
        interrupted = True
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
    rc = 130 if interrupted else (proc.returncode if proc.returncode is not None else 1)
    return rc, list(tail)


# --------------------------------------------------------------------------
# optional delegation to other terminal agents installed on this machine
# --------------------------------------------------------------------------

EXTERNAL = ("opencode", "hermes")


def find_external(name: str):
    return shutil.which(name)


def build_external_command(name: str, exe: str, creds: Optional[Credentials], prompt: str, *, readonly: bool = False,
                           unattended: bool = False) -> list:
    if name == "opencode":
        cmd = [exe, "run", prompt]
        if creds is not None and creds.model:
            cmd += ["--model", f"{creds.provider}/{creds.model}"]
        if readonly:
            cmd += ["--agent", "plan"]                  # OpenCode's read-only planning agent
        elif unattended:
            cmd.append("--auto")                        # nobody can approve prompts in a background job
        return cmd
    if name == "hermes":
        return [exe, "chat", "-q", prompt]
    raise EngineError(f"unknown external agent '{name}'")
