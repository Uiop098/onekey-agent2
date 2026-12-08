"""Use the Goose agent (https://github.com/aaif-goose/goose, Apache-2.0) from onekey.

Two ways, both driven by the single onekey key:

1. `--backend goose` runs `goose run` headlessly: the key, provider and model are handed over through the
   environment, so Goose never prompts and never touches the system keyring.
2. Goose's bundled MCP servers (`goose mcp computercontroller` ...) are registered as tools of onekey's own
   agent, so they work with any model onekey can reach.

onekey does not copy Goose's code: `onekey goose install --clone` clones the repository on your machine and can build it.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import config
from .engine import EngineError
from .providers import Credentials

REPO_URL = "https://github.com/aaif-goose/goose.git"
RELEASE_INSTALL = "curl -fsSL https://github.com/aaif-goose/goose/releases/download/stable/download_cli.sh | bash"
DOCS_URL = "https://goose-docs.ai/docs/quickstart"

# onekey provider -> Goose provider id. Only providers whose Goose implementation was checked in its source tree are mapped.
PROVIDER_MAP = {"anthropic": "anthropic", "openai": "openai", "google": "google", "openrouter": "openrouter",
                "xai": "xai", "ollama": "ollama"}

# `goose mcp NAME` serves exactly these bundled extensions over stdio (the `developer` extension is in-process: --with-builtin).
BUNDLED_MCP = ("computercontroller", "autovisualiser", "memory", "tutorial")
DEFAULT_MCP = ("computercontroller",)
MCP_PREFIX = "goose-"


def vendor_dir() -> Path:
    override = os.environ.get("ONEKEY_GOOSE_DIR")
    return Path(override) if override else config.data_dir() / "vendor" / "goose"


def find_goose() -> Optional[str]:
    """ONEKEY_GOOSE_BIN, then PATH, then a build made by `onekey goose install --build`."""
    override = os.environ.get("ONEKEY_GOOSE_BIN")
    if override:
        return shutil.which(override) or (override if os.path.exists(override) else None)
    found = shutil.which("goose")
    if found:
        return found
    built = vendor_dir() / "target" / "release" / "goose"
    return str(built) if built.exists() else None


def get_version(exe: str) -> str:
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r"\d+\.\d+\.\d+\S*", out.stdout or out.stderr or "")
    return m.group(0) if m else ""


# --------------------------------------------------------------------------
# the one key -> Goose
# --------------------------------------------------------------------------

def provider_for(creds: Credentials) -> Tuple[str, Dict[str, str]]:
    """(goose provider id, extra environment). Raises when Goose has no mapping for this provider."""
    gid = PROVIDER_MAP.get(creds.provider)
    if gid is None:
        raise EngineError(
            f"the goose backend cannot be configured from a '{creds.provider}' key. Supported here: {', '.join(PROVIDER_MAP)}. "
            "Run `goose configure` yourself and use `onekey run --backend goose` without a key, or pick another backend.")
    extra: Dict[str, str] = {}
    if gid == "ollama" and creds.base_url:
        extra["OLLAMA_HOST"] = re.sub(r"/v1/?$", "", creds.base_url.rstrip("/"))
    return gid, extra


def build_command(exe: str, prompt: str, creds: Optional[Credentials], *, builtins: Sequence[str] = ("developer",),
                  max_turns: Optional[int] = None) -> list:
    cmd = [exe, "run", "--no-session"]
    if creds is not None and creds.model:
        gid, _ = provider_for(creds)
        cmd += ["--provider", gid, "--model", creds.model]
    if builtins:
        cmd += ["--with-builtin", ",".join(builtins)]
    if max_turns:
        cmd += ["--max-turns", str(max_turns)]
    cmd += ["-t", prompt]
    return cmd


def build_env(creds: Optional[Credentials], mode: str = "auto") -> Dict[str, str]:
    """Environment for a headless Goose run. The key itself is added by engine.build_env under the provider's own variable."""
    env = {"GOOSE_DISABLE_KEYRING": "1", "GOOSE_MODE": mode}        # no keychain prompts that would hang a background job
    if creds is not None and creds.model:
        gid, extra = provider_for(creds)
        env.update(GOOSE_PROVIDER=gid, GOOSE_MODEL=creds.model, **extra)
    return env


# --------------------------------------------------------------------------
# Goose's bundled MCP servers as onekey tools
# --------------------------------------------------------------------------

def mcp_entry(exe: str, name: str) -> dict:
    return {"command": [exe, "mcp", name]}


def enable_tools(cfg: dict, exe: str, names: Sequence[str]) -> List[str]:
    bad = [n for n in names if n not in BUNDLED_MCP]
    if bad:
        raise EngineError(f"unknown goose tool server(s): {', '.join(bad)}. Choose from: {', '.join(BUNDLED_MCP)}")
    servers = dict(cfg.get("mcp") or {})
    for n in names:
        servers[MCP_PREFIX + n] = mcp_entry(exe, n)
    cfg["mcp"] = servers
    return [MCP_PREFIX + n for n in names]


def disable_tools(cfg: dict, names: Sequence[str]) -> List[str]:
    servers = dict(cfg.get("mcp") or {})
    removed = [MCP_PREFIX + n for n in names if servers.pop(MCP_PREFIX + n, None) is not None]
    cfg["mcp"] = servers
    return removed


def enabled_tools(cfg: dict) -> List[str]:
    return sorted(k[len(MCP_PREFIX):] for k in (cfg.get("mcp") or {}) if k.startswith(MCP_PREFIX))


# --------------------------------------------------------------------------
# clone and build (runs on your machine; nothing is bundled)
# --------------------------------------------------------------------------

def install(dest: Optional[Path] = None, *, build: bool = False, cargo_args: Sequence[str] = (), repo: Optional[str] = None,
            say: Callable[[str], None] = print, run=subprocess.run) -> Path:
    """Clone (or fast-forward) the Goose repository, and optionally build the CLI. Returns the path of the clone."""
    repo = repo or os.environ.get("ONEKEY_GOOSE_REPO") or REPO_URL
    dest = Path(dest) if dest else vendor_dir()
    if not shutil.which("git"):
        raise EngineError("git is required to clone the repository")
    if (dest / ".git").exists():
        say(f"updating {dest}")
        out = run(["git", "-C", str(dest), "pull", "--ff-only"], capture_output=True, text=True)
    else:
        say(f"cloning {repo} into {dest} (shallow)")
        dest.parent.mkdir(parents=True, exist_ok=True)
        out = run(["git", "clone", "--depth", "1", repo, str(dest)], capture_output=True, text=True)
    if out.returncode != 0:
        raise EngineError("git failed: " + ((out.stderr or out.stdout).strip().splitlines() or ["unknown error"])[-1])
    if build:
        if not shutil.which("cargo"):
            raise EngineError("building needs the Rust toolchain (cargo): https://rustup.rs . "
                              f"Or install the prebuilt CLI instead:  {RELEASE_INSTALL}")
        say("building goose-cli (this can take a long time and a lot of memory)...")
        out = run(["cargo", "build", "--release", "-p", "goose-cli", *cargo_args], cwd=str(dest), capture_output=True, text=True)
        if out.returncode != 0:
            raise EngineError("cargo build failed: " + ((out.stderr or out.stdout).strip().splitlines() or ["unknown error"])[-1])
        if not (dest / "target" / "release" / "goose").exists():
            raise EngineError("the build finished but target/release/goose was not produced")
    return dest
