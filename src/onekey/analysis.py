"""Task analysis: understand the project and the request before the agent acts."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from .tools import IGNORED_DIRS

LANGS = {
    ".py": "Python", ".js": "JavaScript", ".jsx": "JavaScript", ".ts": "TypeScript", ".tsx": "TypeScript",
    ".html": "HTML", ".css": "CSS", ".java": "Java", ".kt": "Kotlin", ".go": "Go", ".rs": "Rust",
    ".c": "C", ".h": "C", ".cpp": "C++", ".cs": "C#", ".rb": "Ruby", ".php": "PHP", ".sh": "Shell",
    ".swift": "Swift", ".sql": "SQL", ".md": "Markdown",
}
MANIFESTS = ["package.json", "pyproject.toml", "requirements.txt", "setup.py", "Cargo.toml", "go.mod",
             "pom.xml", "build.gradle", "Gemfile", "composer.json", "Makefile", "Dockerfile"]
CODE_EXT = {e for e, n in LANGS.items() if n not in ("Markdown",)}


@dataclass
class ProjectInfo:
    files: int = 0
    lines: int = 0
    languages: List[str] = field(default_factory=list)
    manifests: List[str] = field(default_factory=list)
    has_tests: bool = False
    has_readme: bool = False
    git_branch: Optional[str] = None
    git_dirty: Optional[int] = None
    truncated: bool = False

    def one_line(self) -> str:
        langs = ", ".join(self.languages[:3]) or "no recognised code"
        git = f"git {self.git_branch}" + (f" ({self.git_dirty} changed)" if self.git_dirty else "") if self.git_branch else "no git"
        noun = "file" if self.files == 1 and not self.truncated else "files"
        return f"{self.files}{'+' if self.truncated else ''} {noun}, {langs}, {git}"


def scan_project(root, max_files=5000) -> ProjectInfo:
    root = Path(root)
    info, exts = ProjectInfo(), Counter()
    counted = 0
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS and not d.startswith(".")]
        depth = len(Path(dirpath).relative_to(root).parts)
        for name in files:
            info.files += 1
            if info.files >= max_files:
                info.truncated = True
                break
            ext = Path(name).suffix.lower()
            exts[ext] += 1
            low = name.lower()
            if depth == 0 and name in MANIFESTS:
                info.manifests.append(name)
            if depth == 0 and low.startswith("readme"):
                info.has_readme = True
            if low.startswith("test_") or low.endswith(("_test.py", ".test.js", ".test.ts", ".spec.js", ".spec.ts", "_test.go")):
                info.has_tests = True
            if ext in CODE_EXT and counted < 400:
                try:
                    fp = Path(dirpath) / name
                    if fp.stat().st_size < 200_000:
                        with open(fp, "rb") as fh:
                            info.lines += sum(1 for _ in fh)
                        counted += 1
                except OSError:
                    pass
        if any(part in ("tests", "test", "__tests__", "spec") for part in Path(dirpath).relative_to(root).parts):
            info.has_tests = True
        if info.truncated:
            break
    by_lang = Counter()
    for ext, n in exts.items():
        if ext in LANGS and ext in CODE_EXT:
            by_lang[LANGS[ext]] += n
    info.languages = [name for name, _ in by_lang.most_common(5)]
    try:
        out = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "-b"], capture_output=True,
                             text=True, timeout=5)
        if out.returncode == 0:
            lines = out.stdout.splitlines()
            head = lines[0] if lines else ""
            branch = head[3:].split("...")[0] if head.startswith("## ") else "HEAD"
            info.git_branch = branch.replace("No commits yet on ", "").replace("Initial commit on ", "")
            info.git_dirty = max(0, len(lines) - 1)
    except (OSError, subprocess.SubprocessError):
        pass
    return info


# -- heuristic classification ----------------------------------------------

CATEGORIES = [
    ("review", ["review", "audit", "inspect", "find problems", "security check", "code smell"]),
    ("explain", ["explain", "what does", "how does", "summarize", "summarise", "walk me through", "describe how", "overview"]),
    ("bugfix", ["fix", "bug", "error", "crash", "broken", "fails", "failing", "traceback", "exception", "not working", "doesn't work"]),
    ("tests", ["test", "coverage"]),
    ("docs", ["document", "readme", "docstring", "comment"]),
    ("refactor", ["refactor", "clean up", "cleanup", "restructure", "rename", "simplify", "reorganize"]),
    ("feature", ["add", "create", "build", "implement", "make", "support", "generate", "write", "scaffold"]),
]
HIGH_RISK = ["delete", "remove", "drop ", "wipe", "force", "production", "deploy", "publish", "push", "sudo", "rm -rf", "reset --hard", "overwrite everything"]
MED_RISK = ["migrate", "migration", "database", "credentials", "password", "secret", "token", "rewrite", "install", "upgrade", "rename"]
BIG_WORDS = ["entire", "whole", "all files", "every file", "across", "everything", "migrate", "rewrite", "from scratch"]


@dataclass
class Analysis:
    category: str = "general"
    complexity: str = "simple"
    est_steps: str = "5-10"
    max_steps: int = 20
    risk: str = "low"
    risk_flags: List[str] = field(default_factory=list)
    read_only: bool = False
    suggested_mode: str = "auto"
    notes: List[str] = field(default_factory=list)
    plan_summary: str = ""
    plan_steps: List[str] = field(default_factory=list)
    plan_files: List[str] = field(default_factory=list)
    plan_risks: List[str] = field(default_factory=list)
    plan_checks: List[str] = field(default_factory=list)

    def one_line(self) -> str:
        return f"{self.category} · {self.complexity} · risk {self.risk} · mode {self.suggested_mode}"

    def context_block(self) -> str:
        parts = [f"Task analysis: type={self.category}, complexity={self.complexity}, risk={self.risk}."]
        if self.read_only:
            parts.append("This is a read-only task: do not modify files.")
        if self.plan_summary:
            parts.append(f"Plan summary: {self.plan_summary}")
        for i, step in enumerate(self.plan_steps, 1):
            parts.append(f"  {i}. {step}")
        if self.plan_checks:
            parts.append("Done when: " + "; ".join(self.plan_checks))
        return "\n".join(parts)


def analyze_task(task: str, info: Optional[ProjectInfo] = None, read_only_hint: Optional[bool] = None) -> Analysis:
    low = task.lower()
    a = Analysis()
    for name, words in CATEGORIES:
        if any(re.search(r"\b" + re.escape(w), low) for w in words):
            a.category = name
            break
    a.read_only = a.category in ("review", "explain") if read_only_hint is None else read_only_hint
    if read_only_hint is False and a.category in ("review", "explain"):
        a.read_only = False

    a.risk_flags = [w.strip() for w in HIGH_RISK if w in low]
    medium = [w for w in MED_RISK if w in low]
    if a.read_only:
        a.risk, a.risk_flags = "low", []
    elif a.risk_flags:
        a.risk = "high"
    elif medium:
        a.risk, a.risk_flags = "medium", medium
    if info and info.git_branch is None and not a.read_only and a.risk == "low":
        a.notes.append("not under git: changes cannot be undone easily")
    if info and info.git_dirty and not a.read_only:
        a.notes.append(f"{info.git_dirty} uncommitted change(s) already present")

    words = len(low.split())
    score = (1 if words > 40 else 0) + (1 if words > 100 else 0)
    score += 1 if len(re.findall(r"\band\b|,|;|\bthen\b", low)) >= 3 else 0
    score += min(2, sum(1 for w in BIG_WORDS if w in low))
    if info and info.files > 300:
        score += 1
    if a.category in ("explain", "review") and score > 0:
        score -= 1
    a.complexity = "simple" if score <= 0 else "moderate" if score <= 2 else "complex"
    a.est_steps, a.max_steps = {"simple": ("5-10", 20), "moderate": ("10-25", 35), "complex": ("25-40", 60)}[a.complexity]
    a.suggested_mode = "readonly" if a.read_only else "auto"
    if info and not info.has_tests and a.category in ("bugfix", "refactor", "feature"):
        a.notes.append("no tests found: the agent will verify by running the code instead")
    return a


# -- optional model-written plan -----------------------------------------

PLAN_SYSTEM = ("You are a planning assistant for a coding agent. Reply with ONLY one JSON object, no prose, "
               'with keys: "summary" (string), "steps" (list of short strings), "files" (likely files to touch, '
               'list of strings), "risks" (list of strings), "checks" (how to know it is done, list of strings). '
               "Keep every list under 8 items.")


def parse_plan(text: str) -> Optional[dict]:
    if not text:
        return None
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None

    def strs(key):
        v = data.get(key, [])
        return [str(x)[:200] for x in v][:8] if isinstance(v, list) else []

    return {"summary": str(data.get("summary", ""))[:300], "steps": strs("steps"), "files": strs("files"),
            "risks": strs("risks"), "checks": strs("checks")}


def ai_plan(client, task: str, info: ProjectInfo, analysis: Analysis) -> Optional[Analysis]:
    prompt = (f"Project: {info.one_line()}; manifests: {', '.join(info.manifests) or 'none'}; "
              f"tests present: {info.has_tests}.\nTask: {task}")
    try:
        reply = client.chat(PLAN_SYSTEM, [{"role": "user", "text": prompt}], None)
    except Exception:
        return None
    plan = parse_plan(reply.text)
    if not plan:
        return None
    analysis.plan_summary, analysis.plan_steps = plan["summary"], plan["steps"]
    analysis.plan_files, analysis.plan_risks, analysis.plan_checks = plan["files"], plan["risks"], plan["checks"]
    return analysis


def render(ui, task: str, info: ProjectInfo, a: Analysis, root: str, mode: str) -> None:
    risk_style = {"low": "green", "medium": "yellow", "high": "red"}[a.risk]
    lines = [
        ("Task      " + a.category + ("  (read-only)" if a.read_only else ""), None),
        (f"Size      {a.complexity}  ~{a.est_steps} steps", None),
        (f"Risk      {a.risk}" + (f"  [{', '.join(a.risk_flags)}]" if a.risk_flags else ""), risk_style),
        (f"Mode      {mode}", None),
        (f"Project   {info.one_line()}", "dim"),
    ]
    for note in a.notes:
        lines.append((f"Note      {note}", "yellow"))
    if a.plan_summary:
        lines.append(("", None))
        lines.append((f"Plan      {a.plan_summary}", "bold"))
        for i, step in enumerate(a.plan_steps, 1):
            lines.append((f"  {i}. {step}", None))
        if a.plan_files:
            lines.append(("Files     " + ", ".join(a.plan_files), "dim"))
        for r in a.plan_risks:
            lines.append((f"Risk      {r}", "yellow"))
        if a.plan_checks:
            lines.append(("Done when " + "; ".join(a.plan_checks), "dim"))
    ui.panel("task analysis", lines)
