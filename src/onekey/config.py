"""Settings and data locations. Supports profiles (isolated config, memory, skills, sessions)."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

DEFAULTS = {
    "provider": None,       # provider id, e.g. "anthropic", "ollama"
    "model": None,          # model id, or "provider/model"
    "api_key": None,        # the one API key (prefer ONEKEY_API_KEY)
    "base_url": None,       # custom endpoint
    "context": None,        # context window in tokens (overrides the provider default)
    "mode": None,           # auto | ask | readonly
    "stream": True,         # stream tokens as they arrive
    "tool_mode": "auto",    # auto | native | prompt  (prompt = tools via text, for models without tool support)
    "learn": "auto",        # auto | ask | off  (Hermes-style self-learning)
    "compact_at": 0.5,      # compress the conversation at this fraction of the context window
    "permissions": [],      # [{"tool": "run", "pattern": "git status*", "action": "allow"}]
    "providers": {},        # custom providers
    "mcp": {},              # MCP servers: {"name": {"command": ["cmd", "arg"], "env": {}}}
    "backends": {},         # custom agent backends: {"name": {"command": ["tool", "--flag", "{prompt}"]}}
    "routing": [],          # [{"match": "regex or task type", "backend": "claude"}] used by --backend auto
    "goose_builtins": ["developer"],   # built-in extensions the goose backend turns on
    "engine": None,         # optional external agent command (--backend engine)
    "extra_args": [],
    "engine_env": {},
}


class ConfigError(Exception):
    pass


def profile_name() -> str:
    return os.environ.get("ONEKEY_PROFILE", "").strip()


def _profile_dir(base: Path) -> Path:
    name = profile_name()
    return base / "profiles" / name if name else base


def config_path() -> Path:
    override = os.environ.get("ONEKEY_CONFIG")
    if override:
        return Path(override)
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "onekey"
    return _profile_dir(base) / "config.json"


def data_dir() -> Path:
    """Where memory, skills, sessions and history live."""
    override = os.environ.get("ONEKEY_DATA")
    if override:
        return Path(override)
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "onekey"
    return _profile_dir(base)


def load(path=None) -> dict:
    p = Path(path) if path else config_path()
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return json.loads(json.dumps(DEFAULTS))
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{p} is not valid JSON ({exc}). Fix or delete it.") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{p} must contain a JSON object.")
    merged = json.loads(json.dumps(DEFAULTS))
    merged.update({k: v for k, v in data.items() if k in DEFAULTS})
    return merged


def save(cfg: dict, path=None) -> Path:
    p = Path(path) if path else config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".cfg-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({k: cfg.get(k, DEFAULTS[k]) for k in DEFAULTS}, fh, indent=2)
            fh.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return p


def mask(secret) -> str:
    if not secret:
        return "(none)"
    if len(secret) <= 10:
        return "***"
    return f"{secret[:4]}...{secret[-2:]}"
