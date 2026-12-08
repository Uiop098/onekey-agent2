"""Ready-made task prompts for `onekey do`."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

GUARD = (
    "Ground rules: work only inside the current working directory. Do not delete "
    "or overwrite anything outside it. Do not commit, push, publish, deploy or "
    "send anything over the network unless the task explicitly asks for it. "
    "Work on your own until the task is finished, then give a short summary of "
    "what you did and anything you could not finish."
)

READ_ONLY = "This is a read-only task: do NOT modify, create or delete any files."


@dataclass(frozen=True)
class Task:
    summary: str
    body: str
    read_only: bool = False


TASKS = {
    "fix-bugs": Task(
        "Find and fix real bugs",
        "Review {target}. Find real bugs: crashes, wrong logic, unhandled errors, "
        "off-by-one mistakes. Fix each one with the smallest safe change. Afterwards "
        "run the project's tests, or at least a syntax check, and report the result.",
    ),
    "add-tests": Task(
        "Write missing tests",
        "Look at {target} and add automated tests for the important behaviour that "
        "has no tests yet. Use the test framework the project already uses (or the "
        "standard library if there is none). Run the tests and make sure they pass.",
    ),
    "refactor": Task(
        "Clean up code without changing behaviour",
        "Refactor {target} for readability and maintainability: remove duplication, "
        "split overly long functions, give things clear names. Behaviour must not "
        "change. Run the tests before and after to prove it.",
    ),
    "document": Task(
        "Improve docs and comments",
        "Improve the documentation for {target}: accurate docstrings for public "
        "functions, a clear README with install and usage steps, and comments only "
        "where the code is not self-explanatory. Do not change program behaviour.",
    ),
    "review": Task(
        "Code review",
        "Do a careful code review of {target}. Report bugs, security problems, "
        "performance issues and unclear code, ordered by severity, with file and "
        "line references and a suggested fix for each.",
        read_only=True,
    ),
    "explain": Task(
        "Explain how the code works",
        "Explain how {target} works: its structure, the main flow of execution, and "
        "the parts a newcomer is most likely to misunderstand.",
        read_only=True,
    ),
    "audit-deps": Task(
        "Audit dependencies",
        "Inspect the dependency files in {target}. List each dependency with its "
        "version, point out ones that look outdated, unused or risky, and propose "
        "an upgrade plan. Do not change any files.",
        read_only=True,
    ),
    "scaffold": Task(
        "Create a new project from a description",
        "Create a working starter project in {target} that matches the description "
        "below. Include a README, a .gitignore and at least one test, and make sure "
        "it runs.",
    ),
}


def describe_target(target: str) -> str:
    if target in ("", "."):
        return "the project in the current directory"
    return f"`{target}`"


def build_prompt(name: str, target: str = ".", notes: Optional[str] = None) -> str:
    if name not in TASKS:
        raise KeyError(name)
    task = TASKS[name]
    parts = [task.body.format(target=describe_target(target))]
    if notes:
        parts.append(f"Additional instructions from the user: {notes}")
    if task.read_only:
        parts.append(READ_ONLY)
    parts.append(GUARD)
    return "\n\n".join(parts)


def with_guard(prompt: str) -> str:
    return f"{prompt}\n\n{GUARD}"
