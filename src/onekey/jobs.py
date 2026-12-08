"""Background jobs: detached runs with logs, status, stop, git-worktree isolation and notifications."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, Optional

from . import config

ACTIVE = ("queued", "running")


class JobError(Exception):
    pass


@dataclass
class Job:
    id: str
    task: str
    backend: str = "builtin"
    cwd: str = ""
    run_cwd: str = ""                     # where the job actually works (the worktree, when isolated)
    status: str = "queued"                # queued | running | done | failed | stopped
    pid: int = 0
    created: float = 0.0
    started: float = 0.0
    finished: float = 0.0
    exit_code: Optional[int] = None
    name: str = ""
    worktree: str = ""
    branch: str = ""
    repo_root: str = ""
    commit: str = ""
    diffstat: str = ""
    summary: str = ""
    error: str = ""
    session_id: str = ""
    changed: List[str] = field(default_factory=list)
    notify: bool = True
    args: dict = field(default_factory=dict)


def jobs_dir() -> Path:
    return config.data_dir() / "jobs"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".job-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


class JobStore:
    def __init__(self, base: Optional[Path] = None):
        self.base = Path(base) if base else jobs_dir()

    def path(self, job_id: str) -> Path:
        return self.base / job_id / "job.json"

    def log_path(self, job_id: str) -> Path:
        return self.base / job_id / "log.txt"

    def create(self, task: str, backend: str, cwd: str, args: dict, name: str = "", notify: bool = True) -> Job:
        job = Job(id=uuid.uuid4().hex[:6], task=task, backend=backend, cwd=cwd, run_cwd=cwd, created=time.time(),
                  name=name, notify=notify, args=args)
        self.save(job)
        self.log_path(job.id).touch()
        return job

    def save(self, job: Job) -> None:
        _atomic_write(self.path(job.id), json.dumps(asdict(job), indent=1))

    def load(self, job_id: str) -> Job:
        try:
            data = json.loads(self.path(job_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise JobError(f"no such job: {job_id}")
        known = {k: v for k, v in data.items() if k in Job.__dataclass_fields__}
        return Job(**known)

    def update(self, job_id: str, **fields) -> Job:
        job = self.load(job_id)
        for k, v in fields.items():
            setattr(job, k, v)
        self.save(job)
        return job

    def find(self, prefix: str) -> Job:
        if not self.base.is_dir():
            raise JobError(f"no such job: {prefix}")
        ids = [p.name for p in self.base.iterdir() if p.is_dir() and (p / "job.json").exists()
               and (p.name.startswith(prefix) or (self._name(p.name) == prefix))]
        if not ids:
            raise JobError(f"no such job: {prefix}")
        if len(ids) > 1:
            raise JobError(f"'{prefix}' matches several jobs: {', '.join(sorted(ids))}")
        return refresh(self, self.load(ids[0]))

    def _name(self, job_id: str) -> str:
        try:
            return self.load(job_id).name
        except JobError:
            return ""

    def list(self) -> List[Job]:
        if not self.base.is_dir():
            return []
        jobs = []
        for p in self.base.iterdir():
            if (p / "job.json").exists():
                try:
                    jobs.append(refresh(self, self.load(p.name)))
                except JobError:
                    continue
        return sorted(jobs, key=lambda j: j.created, reverse=True)

    def remove(self, job_id: str) -> None:
        shutil.rmtree(self.base / job_id, ignore_errors=True)

    def read_log(self, job_id: str, tail: Optional[int] = None) -> str:
        try:
            text = self.log_path(job_id).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        if tail:
            text = "\n".join(text.splitlines()[-tail:]) + "\n"
        return text

    def follow(self, job_id: str, poll: float = 0.3, sleep=time.sleep) -> Iterator[str]:
        """Yield new log text until the job is no longer active."""
        pos = 0
        while True:
            try:
                with open(self.log_path(job_id), "rb") as fh:
                    fh.seek(pos)
                    chunk = fh.read()
                    pos += len(chunk)
            except OSError:
                chunk = b""
            if chunk:
                yield chunk.decode("utf-8", "replace")
            if self.load(job_id).status not in ACTIVE and not chunk:
                return
            if not chunk:
                refresh(self, self.load(job_id))
                sleep(poll)


# --------------------------------------------------------------------------
# process management
# --------------------------------------------------------------------------

def is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)       # reap it if it is our own child
        if done == pid:
            return False
    except (ChildProcessError, OSError):
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def refresh(store: JobStore, job: Job) -> Job:
    """A job marked active whose process is gone has died: record that."""
    if job.status == "running" and job.pid and not is_alive(job.pid):
        job = store.update(job.id, status="failed", finished=time.time(), error=job.error or "the job process died unexpectedly")
    return job


def spawn(store: JobStore, job: Job, env: Optional[dict] = None) -> Job:
    if os.name != "posix":
        raise JobError("background jobs need Linux, macOS or Termux")
    with open(store.log_path(job.id), "ab") as log:
        proc = subprocess.Popen([sys.executable, "-m", "onekey", "_job", job.id], stdin=subprocess.DEVNULL, stdout=log,
                                stderr=log, start_new_session=True, env=env, cwd=job.cwd or None)
    return store.update(job.id, pid=proc.pid, status="running", started=time.time())


def stop(store: JobStore, job: Job, grace: float = 5.0, sleep=time.sleep) -> Job:
    if job.status not in ACTIVE:
        raise JobError(f"job {job.id} is already {job.status}")
    if job.pid and is_alive(job.pid):
        try:
            os.killpg(job.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        deadline = time.time() + grace
        while time.time() < deadline and is_alive(job.pid):
            sleep(0.1)
        if is_alive(job.pid):
            try:
                os.killpg(job.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    return store.update(job.id, status="stopped", finished=time.time(), error="stopped by the user")


# --------------------------------------------------------------------------
# git worktrees (isolation for parallel jobs)
# --------------------------------------------------------------------------

def _git(cwd, *args, check=True) -> str:
    try:
        out = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        raise JobError(f"git failed: {exc}")
    if check and out.returncode != 0:
        raise JobError((out.stderr or out.stdout).strip() or f"git {' '.join(args)} failed")
    return out.stdout.strip()


def create_worktree(store: JobStore, job: Job) -> Job:
    cwd = Path(job.cwd).resolve()
    try:
        root = Path(_git(cwd, "rev-parse", "--show-toplevel")).resolve()
        _git(root, "rev-parse", "--verify", "HEAD")
    except JobError:
        raise JobError("--worktree needs a git repository with at least one commit")
    wt = store.base.parent / "worktrees" / job.id
    branch = f"onekey/{job.id}"
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(root, "worktree", "add", "-q", "-b", branch, str(wt), "HEAD")
    rel = cwd.relative_to(root) if cwd != root else Path(".")
    return store.update(job.id, worktree=str(wt), branch=branch, repo_root=str(root), run_cwd=str((wt / rel).resolve()))


def finish_worktree(store: JobStore, job: Job) -> Job:
    """Commit whatever the job changed on its branch, so the result is portable."""
    if not job.worktree or not Path(job.worktree).is_dir():
        return job
    if not _git(job.worktree, "status", "--porcelain", check=False):
        return job
    _git(job.worktree, "add", "-A")
    msg = f"onekey job {job.id}: {job.task[:60]}"
    _git(job.worktree, "-c", "user.name=onekey", "-c", "user.email=onekey@localhost", "commit", "-q", "-m", msg)
    sha = _git(job.worktree, "rev-parse", "--short", "HEAD")
    stat = _git(job.worktree, "diff", "--stat", "HEAD~1", "HEAD", check=False)
    return store.update(job.id, commit=sha, diffstat=stat)


def _identity_args(repo: str) -> list:
    """git needs a committer identity to create a merge commit; fall back to a neutral one when none is configured."""
    have = subprocess.run(["git", "-C", repo, "config", "user.email"], capture_output=True, text=True).stdout.strip()
    return [] if have else ["-c", "user.name=onekey", "-c", "user.email=onekey@localhost"]


def merge_job(job: Job) -> str:
    if not job.branch or not job.repo_root:
        raise JobError("this job did not use a worktree, so there is nothing to merge")
    if not job.commit:
        raise JobError("the job made no changes")
    out = subprocess.run(["git", "-C", job.repo_root, *_identity_args(job.repo_root), "merge", "--no-edit", job.branch],
                         capture_output=True, text=True)
    if out.returncode != 0:
        detail = (out.stdout + out.stderr).strip()
        subprocess.run(["git", "-C", job.repo_root, "merge", "--abort"], capture_output=True)
        if "CONFLICT" in detail:
            raise JobError("merge failed (conflicts); aborted. Resolve manually: git merge " + job.branch)
        raise JobError("merge failed: " + (detail.splitlines()[-1] if detail else "unknown git error") + ". Try manually: git merge " + job.branch)
    return out.stdout.strip() or f"merged {job.branch}"


def remove_worktree(job: Job, delete_branch: bool = False) -> None:
    if job.worktree and job.repo_root and Path(job.repo_root).is_dir():
        _git(job.repo_root, "worktree", "remove", "--force", job.worktree, check=False)
        shutil.rmtree(job.worktree, ignore_errors=True)
        _git(job.repo_root, "worktree", "prune", check=False)
        if delete_branch and job.branch:
            _git(job.repo_root, "branch", "-D", job.branch, check=False)


# --------------------------------------------------------------------------
# notifications and formatting
# --------------------------------------------------------------------------

def notify(title: str, body: str) -> bool:
    """Best-effort desktop / phone notification. Never raises."""
    body = body[:200]
    attempts = [["termux-notification", "--title", title, "--content", body],
                ["notify-send", title, body]]
    if sys.platform == "darwin":
        attempts.append(["osascript", "-e", f'display notification {json.dumps(body)} with title {json.dumps(title)}'])
    for cmd in attempts:
        if shutil.which(cmd[0]):
            try:
                if subprocess.run(cmd, capture_output=True, timeout=10).returncode == 0:
                    return True
            except (OSError, subprocess.SubprocessError):
                continue
    return False


def duration(job: Job, now: Optional[float] = None) -> str:
    if not job.started:
        return "-"
    secs = int((job.finished or (now or time.time())) - job.started)
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m{secs % 60:02d}s"
    return f"{secs // 3600}h{(secs % 3600) // 60:02d}m"
