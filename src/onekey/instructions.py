"""Project instructions from AGENTS.md files (global, then repo root down to the working folder)."""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Set

from . import config
from .memory import find_root

MAX_TOTAL = 12000

INIT_PROMPT = (
    "Explore this project and write an AGENTS.md file at its root for future coding agents. "
    "Include: what the project is, how to build/run/test it (verify the commands actually work), "
    "the folder structure in a few lines, code conventions you can observe, and anything easy to get wrong. "
    "Keep it under 80 lines, concrete and factual. If AGENTS.md already exists, improve it instead of replacing it."
)


def global_file() -> Path:
    return config.config_path().parent / "AGENTS.md"


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except (OSError, UnicodeError):
        return None


def chain(root: Path, workdir: Path) -> List[Path]:
    """AGENTS.md candidates from the repo root down to workdir."""
    try:
        parts = workdir.relative_to(root).parts
    except ValueError:
        return [root / "AGENTS.md"]
    dirs = [root]
    for part in parts:
        dirs.append(dirs[-1] / part)
    return [d / "AGENTS.md" for d in dirs]


def load(workdir) -> tuple:
    """Returns (text, loaded_paths)."""
    workdir = Path(workdir).resolve()
    root = find_root(workdir)
    files = [global_file()] + chain(root, workdir)
    blocks, loaded, total = [], set(), 0
    for f in files:
        text = _read(f)
        if text and total + len(text) <= MAX_TOTAL:
            blocks.append(f"Instructions from {f}:\n{text}")
            loaded.add(str(f))
            total += len(text)
    return "\n\n".join(blocks), loaded


def nested_for(file_path: Path, root: Path, loaded: Set[str]) -> str:
    """AGENTS.md files in folders between root and the file that were not loaded yet."""
    out = []
    for f in chain(root, file_path.parent):
        if str(f) in loaded:
            continue
        text = _read(f)
        loaded.add(str(f))
        if text:
            out.append(f"[Instructions from {f}]\n{text[:4000]}")
    return "\n\n".join(out)
