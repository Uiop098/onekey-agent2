"""Code With AI, the terminal UI bundled with onekey, started with the one key.

onekey resolves the key/provider/model exactly as for any other command, then starts the TUI through
`cwai_runner.py`, which gives it those settings in memory. Nothing is written to the TUI's own config file,
and the key is never put on a command line.
"""

from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import llm, providers
from .engine import EngineError
from .providers import Credentials

VENDORED = Path(__file__).parent / "vendor" / "code_with_ai.py"
RUNNER = Path(__file__).with_name("cwai_runner.py")

# (module to import, pip package) for everything the TUI needs. It would install these silently by itself; onekey asks first.
REQUIRED = (("requests", "requests"), ("pygments", "pygments"), ("prompt_toolkit", "prompt_toolkit"),
            ("flask", "flask"), ("telebot", "pyTelegramBotAPI"))

# onekey provider -> the TUI's provider key. Everything else goes through its OpenAI-compatible "custom" provider.
PROVIDER_MAP = {"anthropic": "anthropic", "openai": "openai", "groq": "groq", "google": "gemini", "openrouter": "openrouter",
                "together": "together", "mistral": "mistral", "cerebras": "cerebras"}
START_MODES = {"chat": "chat", "editor": "editor", "ai-only": "ai_only", "menu": "menu"}


def find_script(override: Optional[str] = None) -> Optional[Path]:
    for candidate in (override, os.environ.get("ONEKEY_CWAI")):
        if candidate:
            p = Path(candidate).expanduser()
            return p if p.is_file() else None
    return VENDORED if VENDORED.is_file() else None


def missing_deps(find_spec: Callable = importlib.util.find_spec) -> List[str]:
    """pip package names that are not importable yet."""
    out = []
    for module, package in REQUIRED:
        try:
            if find_spec(module) is None:
                out.append(package)
        except (ImportError, ValueError):
            out.append(package)
    return out


def ensure_deps(say: Callable[[str], None], confirm: Optional[Callable[[str], bool]], auto: bool = False,
                python: str = sys.executable, run=subprocess.run, missing: Optional[List[str]] = None) -> None:
    """Install missing packages only with consent. Raises EngineError when they stay missing."""
    need = missing_deps() if missing is None else missing
    if not need:
        return
    cmd = [python, "-m", "pip", "install", *need]
    pretty = " ".join(cmd[2:])
    if not (auto or (confirm and confirm(f"Code With AI needs {', '.join(need)}. Install them with pip now?"))):
        raise EngineError(f"Code With AI needs: {', '.join(need)}. Install them with:  python -m {pretty}   "
                          "(or run onekey tui --install-deps)")
    say(f"installing {', '.join(need)} ...")
    out = run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise EngineError("pip failed: " + ((out.stderr or out.stdout).strip().splitlines() or ["unknown error"])[-1])


def settings(creds: Optional[Credentials]) -> Optional[Dict[str, str]]:
    """How the TUI should be configured for these credentials (None: let the TUI ask for itself)."""
    if creds is None:
        return None
    default = providers.PROVIDERS[creds.provider].base_url if creds.provider in providers.PROVIDERS else None
    custom_url = bool(creds.base_url) and creds.base_url != default
    model = creds.model or "auto"
    key = PROVIDER_MAP.get(creds.provider)
    if key and not (custom_url and creds.protocol == "openai"):
        endpoint = creds.base_url.rstrip("/") + "/v1/messages" if (custom_url and creds.protocol == "anthropic") else ""
        return {"provider": key, "model": model, "endpoint": endpoint, "key": creds.api_key, "label": ""}
    if creds.protocol != "openai" or not creds.base_url:
        raise EngineError(f"the TUI cannot use '{creds.provider}' (it needs an OpenAI-compatible endpoint: set --base-url)")
    base = creds.base_url.rstrip("/")
    endpoint = base if base.endswith("/chat/completions") else base + "/chat/completions"
    return {"provider": "custom", "model": model, "endpoint": endpoint, "key": creds.api_key or "none",
            "label": f"{creds.provider} (via onekey)"}


def check_endpoint(conf: Optional[Dict[str, str]]) -> None:
    """Same rule as onekey's own transport: never send a key over plain http to a public host."""
    if not conf or not conf["endpoint"] or conf["key"] in ("", "none"):
        return
    import urllib.parse
    parts = urllib.parse.urlsplit(conf["endpoint"])
    if parts.scheme == "http" and parts.hostname and not llm._is_private_host(parts.hostname) and not os.environ.get("ONEKEY_ALLOW_INSECURE"):
        raise EngineError(f"refusing to send an API key over plain http to {parts.hostname}. Use https, or set ONEKEY_ALLOW_INSECURE=1.")


def build_launch(conf: Optional[Dict[str, str]], script: Path, start: str, python: str = sys.executable,
                 base_env: Optional[dict] = None) -> Tuple[list, dict]:
    """(command, environment). The key travels in the environment, never in the command line."""
    env = {k: v for k, v in (os.environ if base_env is None else base_env).items() if not k.startswith("ONEKEY_")}
    env["ONEKEY_CWAI_START"] = START_MODES.get(start, "chat")
    if conf:
        env.update(ONEKEY_CWAI_PROVIDER=conf["provider"], ONEKEY_CWAI_MODEL=conf["model"], ONEKEY_CWAI_ENDPOINT=conf["endpoint"],
                   ONEKEY_CWAI_KEY=conf["key"], ONEKEY_CWAI_LABEL=conf["label"])
    return [python, str(RUNNER), str(script)], env


def launch(cmd: list, env: dict, cwd: str, run=subprocess.run) -> int:
    """Run the TUI in the foreground. It handles Ctrl-C itself, so onekey just waits."""
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        return run(cmd, cwd=cwd, env=env).returncode
    finally:
        signal.signal(signal.SIGINT, previous)
