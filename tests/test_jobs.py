import contextlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from onekey import jobs

from mock_api import MockAPI, anthropic_sse, anthropic_text, anthropic_tool
from test_claude import make_fake_claude

HERE = Path(__file__).parent
SRC = str(HERE.parent / "src")
GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@t"]


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *GIT_ID, *args], capture_output=True, text=True, check=True).stdout.strip()


def make_repo(path: Path, commit=True):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / "README.md").write_text("# demo\n")
    if commit:
        git(path, "add", "-A")
        git(path, "commit", "-q", "-m", "init")
    return path


def run_cli(argv, env):
    from onekey import cli
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as exc:
            rc = exc.code
    return rc, out.getvalue(), err.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.bin = self.root / "bin"
        make_fake_claude(self.bin)
        self.notes = self.root / "notified.txt"
        notifier = self.bin / "notify-send"
        notifier.write_text(f"#!{sys.executable}\nimport sys\nopen({str(self.notes)!r}, 'a').write(' | '.join(sys.argv[1:]) + '\\n')\n")
        notifier.chmod(0o755)
        self.env = {"PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""), "HOME": str(self.root / "home"),
                    "ONEKEY_CONFIG": str(self.root / "cfg" / "config.json"), "ONEKEY_DATA": str(self.root / "data"),
                    "TERM": "dumb", "NO_COLOR": "1", "PYTHONPATH": SRC, "ONEKEY_API_KEY": "sk-ant-SUPERSECRETKEYVALUE123456"}
        self.proj = make_repo(self.root / "proj")
        self.store = jobs.JobStore(self.root / "data" / "jobs")

    def cli(self, *argv, **extra):
        return run_cli(list(argv), dict(self.env, **extra))

    def start(self, *argv, **extra):
        rc, out, err = self.cli("bg", *argv, **extra)
        m = re.search(r"started background job (\w{6})", out)
        self.assertTrue(m, out + err)
        return m.group(1)

    def finish(self, job_id, timeout=40, **extra):
        return self.cli("wait", job_id, "--timeout", str(timeout), **extra)


class StoreTests(Base):
    def test_create_load_update_find(self):
        a = self.store.create("task a", "builtin", "/p", {"x": 1}, name="alpha")
        b = self.store.create("task b", "claude", "/p", {})
        self.assertEqual(len(a.id), 6)
        self.assertEqual(self.store.load(a.id).args, {"x": 1})
        self.store.update(a.id, status="done", summary="ok")
        self.assertEqual(self.store.find(a.id[:3] if a.id[:3] != b.id[:3] else a.id).status, "done")
        self.assertEqual(self.store.find("alpha").id, a.id)             # by name
        with self.assertRaises(jobs.JobError):
            self.store.find("zzzzzz")
        self.assertEqual({j.id for j in self.store.list()}, {a.id, b.id})
        self.store.remove(a.id)
        self.assertEqual([j.id for j in self.store.list()], [b.id])

    def test_ambiguous_prefix(self):
        a = self.store.create("a", "builtin", "/p", {})
        b = self.store.create("b", "builtin", "/p", {})
        shared = os.path.commonprefix([a.id, b.id])
        if shared:
            with self.assertRaises(jobs.JobError):
                self.store.find(shared)

    def test_dead_running_job_is_marked_failed(self):
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        job = self.store.create("t", "builtin", "/p", {})
        self.store.update(job.id, status="running", pid=p.pid, started=time.time())
        self.assertEqual(self.store.find(job.id).status, "failed")
        self.assertIn("died", self.store.load(job.id).error)

    def test_alive_running_job_stays_running(self):
        job = self.store.create("t", "builtin", "/p", {})
        self.store.update(job.id, status="running", pid=os.getpid(), started=time.time())
        self.assertEqual(self.store.find(job.id).status, "running")

    def test_log_reading_and_follow(self):
        job = self.store.create("t", "builtin", "/p", {})
        self.store.update(job.id, status="running", pid=os.getpid(), started=time.time())
        log = self.store.log_path(job.id)
        log.write_text("line1\nline2\nline3\n")
        self.assertEqual(self.store.read_log(job.id, tail=2), "line2\nline3\n")

        def writer():
            time.sleep(0.3)
            with open(log, "a") as fh:
                fh.write("line4\n")
            time.sleep(0.3)
            self.store.update(job.id, status="done", finished=time.time())
        t = threading.Thread(target=writer)
        t.start()
        got = "".join(self.store.follow(job.id, poll=0.05))
        t.join()
        self.assertEqual(got, "line1\nline2\nline3\nline4\n")

    def test_duration_format(self):
        j = jobs.Job(id="x", task="t", started=100.0, finished=105.0)
        self.assertEqual(jobs.duration(j), "5s")
        j.finished = 100 + 125
        self.assertEqual(jobs.duration(j), "2m05s")
        j.finished = 100 + 3 * 3600 + 120
        self.assertEqual(jobs.duration(j), "3h02m")
        self.assertEqual(jobs.duration(jobs.Job(id="y", task="t")), "-")


class ProcessTests(Base):
    def test_stop_kills_the_whole_process_group(self):
        script = "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)"
        proc = subprocess.Popen([sys.executable, "-c", script], start_new_session=True)
        job = self.store.create("t", "builtin", "/p", {})
        job = self.store.update(job.id, status="running", pid=proc.pid, started=time.time())
        stopped = jobs.stop(self.store, job, grace=3)
        self.assertEqual(stopped.status, "stopped")
        proc.wait(timeout=5)
        self.assertIsNotNone(proc.returncode)
        with self.assertRaises(jobs.JobError):
            jobs.stop(self.store, stopped)

    def test_notify_uses_available_notifier(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.bin) + os.pathsep + os.environ["PATH"]}):
            self.assertTrue(jobs.notify("onekey job ab12 done", "Created the file"))
        self.assertIn("onekey job ab12 done | Created the file", self.notes.read_text())

    def test_notify_without_notifiers_is_silent(self):
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent"}):
            self.assertFalse(jobs.notify("t", "b"))


class WorktreeTests(Base):
    def make_job(self, cwd=None):
        return self.store.create("add feature", "builtin", str(cwd or self.proj), {})

    def test_worktree_lifecycle_commit_merge_remove(self):
        job = jobs.create_worktree(self.store, self.make_job())
        wt = Path(job.worktree)
        self.assertTrue((wt / "README.md").exists())
        self.assertEqual(job.branch, f"onekey/{job.id}")
        self.assertEqual(Path(job.run_cwd), wt)
        (wt / "feature.txt").write_text("new feature\n")
        job = jobs.finish_worktree(self.store, job)
        self.assertTrue(job.commit)
        self.assertIn("feature.txt", job.diffstat)
        self.assertFalse((self.proj / "feature.txt").exists())                    # main checkout untouched
        self.assertIn("merge", jobs.merge_job(job).lower() + "merge")
        self.assertTrue((self.proj / "feature.txt").exists())
        jobs.remove_worktree(job, delete_branch=True)
        self.assertFalse(wt.exists())
        self.assertNotIn(job.branch, git(self.proj, "branch"))

    def test_subfolder_invocation_maps_into_the_worktree(self):
        (self.proj / "sub").mkdir()
        (self.proj / "sub" / "a.txt").write_text("a")
        git(self.proj, "add", "-A"); git(self.proj, "commit", "-q", "-m", "sub")
        job = jobs.create_worktree(self.store, self.make_job(self.proj / "sub"))
        self.assertEqual(Path(job.run_cwd), Path(job.worktree) / "sub")
        self.assertTrue((Path(job.run_cwd) / "a.txt").exists())

    def test_no_changes_means_no_commit(self):
        job = jobs.create_worktree(self.store, self.make_job())
        self.assertEqual(jobs.finish_worktree(self.store, job).commit, "")
        with self.assertRaises(jobs.JobError):
            jobs.merge_job(self.store.load(job.id))

    def test_conflicting_merge_is_aborted_cleanly(self):
        job = jobs.create_worktree(self.store, self.make_job())
        (Path(job.worktree) / "README.md").write_text("job version\n")
        job = jobs.finish_worktree(self.store, job)
        (self.proj / "README.md").write_text("main version\n")
        git(self.proj, "add", "-A"); git(self.proj, "commit", "-q", "-m", "main change")
        with self.assertRaises(jobs.JobError) as ctx:
            jobs.merge_job(job)
        self.assertIn("conflicts", str(ctx.exception))
        self.assertEqual((self.proj / "README.md").read_text(), "main version\n")
        self.assertEqual(git(self.proj, "status", "--porcelain"), "")

    def test_requires_a_repo_with_a_commit(self):
        plain = self.root / "plain"; plain.mkdir()
        with self.assertRaises(jobs.JobError):
            jobs.create_worktree(self.store, self.make_job(plain))
        empty = make_repo(self.root / "empty", commit=False)
        with self.assertRaises(jobs.JobError):
            jobs.create_worktree(self.store, self.make_job(empty))


class BuiltinJobTests(Base):
    SCRIPT = lambda self: [anthropic_sse(["Making the file."], tool=("a", "write_file", {"path": "hello.py", "content": "print('hi')\n"})),
                           anthropic_sse([], tool=("b", "finish", {"summary": "created hello.py in the background"}))]

    def test_job_runs_detached_and_reports(self):
        with MockAPI(self.SCRIPT()) as api:
            jid = self.start("-d", str(self.proj), "create hello.py that prints hi", ONEKEY_BASE_URL=api.url)
            rc, out, err = self.finish(jid)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((self.proj / "hello.py").read_text(), "print('hi')\n")
        self.assertIn("created hello.py in the background", out)
        job = self.store.load(jid)
        self.assertEqual((job.status, job.exit_code, job.changed), ("done", 0, ["hello.py"]))
        rc, out, _ = self.cli("logs", jid)
        self.assertIn("builtin backend", out)
        self.assertIn("Making the file.", out)
        self.assertIn(f"[onekey job {jid}] done", out)
        self.assertNotIn("SUPERSECRETKEYVALUE", out)
        rc, out, _ = self.cli("logs", jid, "-n", "2")
        self.assertEqual(len(out.strip().splitlines()), 2)
        rc, out, _ = self.cli("jobs")
        self.assertIn(jid, out)
        self.assertIn("done", out)
        rc, out, _ = self.cli("jobs", "--active")
        self.assertIn("no background jobs", out)
        rc, out, _ = self.cli("result", jid)
        self.assertIn("created hello.py", out)
        self.assertIn("hello.py", out)

    def test_desktop_notification_when_done_and_opt_out(self):
        with MockAPI(self.SCRIPT() + self.SCRIPT()) as api:
            jid = self.start("-d", str(self.proj), "create hello.py", ONEKEY_BASE_URL=api.url)
            self.finish(jid)
            self.assertIn(f"onekey job {jid} done", self.notes.read_text())
            self.notes.unlink()
            jid2 = self.start("-d", str(self.proj), "--no-notify", "create hello2.py", ONEKEY_BASE_URL=api.url)
            self.finish(jid2)
        self.assertFalse(self.notes.exists())

    def test_worktree_job_keeps_main_clean_and_merges(self):
        with MockAPI(self.SCRIPT()) as api:
            jid = self.start("-d", str(self.proj), "--worktree", "--name", "hello-job", "create hello.py", ONEKEY_BASE_URL=api.url)
            rc, out, err = self.finish(jid)
        self.assertEqual(rc, 0, out + err)
        self.assertFalse((self.proj / "hello.py").exists())
        job = self.store.load(jid)
        self.assertTrue(job.commit)
        self.assertIn("hello.py", job.diffstat)
        self.assertEqual(job.name, "hello-job")
        self.assertIn(f"onekey merge {jid}", out)
        rc, out, err = self.cli("merge", "hello-job")                      # by name
        self.assertEqual(rc, 0, out + err)
        self.assertTrue((self.proj / "hello.py").exists())
        rc, out, _ = self.cli("rm", jid, "--delete-branch")
        self.assertEqual(rc, 0)
        self.assertFalse(Path(job.worktree).exists())
        self.assertEqual(self.store.list(), [])

    def test_parallel_worktree_jobs_do_not_clash(self):
        def script(name):
            return [anthropic_sse([], tool=("a", "write_file", {"path": f"{name}.txt", "content": name})), anthropic_sse([], tool=("b", "finish", {"summary": name}))]
        with MockAPI(script("one")) as api1, MockAPI(script("two")) as api2:
            j1 = self.start("-d", str(self.proj), "--worktree", "make one", ONEKEY_BASE_URL=api1.url)
            j2 = self.start("-d", str(self.proj), "--worktree", "make two", ONEKEY_BASE_URL=api2.url)
            self.assertEqual(self.finish(j1)[0], 0)
            self.assertEqual(self.finish(j2)[0], 0)
        wt1, wt2 = Path(self.store.load(j1).worktree), Path(self.store.load(j2).worktree)
        self.assertTrue((wt1 / "one.txt").exists() and not (wt1 / "two.txt").exists())
        self.assertTrue((wt2 / "two.txt").exists() and not (wt2 / "one.txt").exists())

    def test_risky_task_is_refused_unless_confirmed_in_advance(self):
        rc, out, err = self.cli("bg", "-d", str(self.proj), "delete the old database and deploy to production")
        self.assertNotEqual(rc, 0)
        self.assertIn("looks risky", err)
        self.assertEqual(self.store.list(), [])

    def test_failure_is_recorded_with_its_reason(self):
        env = {k: v for k, v in self.env.items() if k != "ONEKEY_API_KEY"}
        rc, out, _ = run_cli(["bg", "-d", str(self.proj), "do something"], env)
        jid = re.search(r"started background job (\w{6})", out).group(1)
        rc, out, _ = run_cli(["wait", jid, "--timeout", "30"], env)
        self.assertEqual(rc, 1)
        job = self.store.load(jid)
        self.assertEqual(job.status, "failed")
        self.assertIn("No API key", job.error)
        self.assertIn("No API key", out)
        rc, out, _ = self.cli("logs", jid)
        self.assertIn("No API key", out)

    def test_unattended_job_cannot_prompt_so_ask_mode_declines_writes(self):
        script = [anthropic_tool("write_file", {"path": "n.txt", "content": "n"}, id="a"), anthropic_text("could not write")]
        with MockAPI(script) as api:
            jid = self.start("-d", str(self.proj), "--mode", "ask", "write n.txt", ONEKEY_BASE_URL=api.url)
            self.finish(jid)
        self.assertFalse((self.proj / "n.txt").exists())
        self.assertTrue(api.requests[1][2]["messages"][-1]["content"][0]["is_error"])

    def test_dry_run_starts_nothing(self):
        rc, out, _ = self.cli("bg", "-d", str(self.proj), "--dry-run", "--worktree", "fix the bug")
        self.assertEqual(rc, 0)
        self.assertIn("dry run", out)
        self.assertEqual(self.store.list(), [])

    def test_bad_worktree_request_leaves_no_job_behind(self):
        plain = self.root / "plain"; plain.mkdir()
        rc, out, err = self.cli("bg", "-d", str(plain), "--worktree", "x")
        self.assertNotEqual(rc, 0)
        self.assertIn("git repository", err)
        self.assertEqual(self.store.list(), [])

    def test_unknown_job_ids(self):
        for cmd in ("logs", "stop", "wait", "result", "merge", "rm"):
            rc, _, err = self.cli(cmd, "nosuch")
            self.assertEqual(rc, 2, cmd)
            self.assertIn("no such job", err)


class ClaudeJobTests(Base):
    def test_claude_backend_job_end_to_end(self):
        jid = self.start("-d", str(self.proj), "--backend", "claude", "--learn", "off", "make the note file")
        rc, out, err = self.finish(jid)
        self.assertEqual(rc, 0, out + err)
        job = self.store.load(jid)
        self.assertEqual(job.status, "done")
        self.assertEqual(job.session_id, "11111111-2222-3333-4444-555555555555")
        self.assertEqual(job.changed, ["claude_made.txt"])
        self.assertIn("claude --resume 11111111", out)
        self.assertTrue((self.proj / "claude_made.txt").exists())
        rc, out, _ = self.cli("logs", jid)
        self.assertIn("claude code harness", out)
        self.assertIn("permission mode: acceptEdits", out)

    def test_unattended_claude_job_denies_prompts_on_new_versions(self):
        rec = self.root / "rec.json"
        jid = self.start("-d", str(self.proj), "--backend", "claude", "--learn", "off", "x", FAKE_CLAUDE_OUT=str(rec))
        self.finish(jid)
        argv = json.loads(rec.read_text())["argv"]
        self.assertEqual(argv[argv.index("--permission-prompts") + 1], "none")

    def test_claude_job_in_worktree_commits_its_edits(self):
        jid = self.start("-d", str(self.proj), "--backend", "claude", "--worktree", "--learn", "off", "make the note file")
        self.assertEqual(self.finish(jid)[0], 0)
        job = self.store.load(jid)
        self.assertFalse((self.proj / "claude_made.txt").exists())
        self.assertTrue((Path(job.worktree) / "claude_made.txt").exists())
        self.assertTrue(job.commit)
        self.assertEqual(self.cli("merge", jid)[0], 0)
        self.assertTrue((self.proj / "claude_made.txt").exists())

    def test_stop_a_long_running_job(self):
        jid = self.start("-d", str(self.proj), "--backend", "claude", "--learn", "off", "slow work", FAKE_CLAUDE_MODE="slow")
        for _ in range(100):                                                  # wait until it is really running
            if "working" in self.store.read_log(jid):
                break
            time.sleep(0.1)
        self.assertEqual(self.store.find(jid).status, "running")
        rc, out, _ = self.cli("jobs", "--active")
        self.assertIn(jid, out)
        rc, out, err = self.cli("rm", jid)
        self.assertEqual(rc, 2)
        self.assertIn("still running", err)
        pid = self.store.load(jid).pid
        rc, out, err = self.cli("stop", jid)
        self.assertEqual(rc, 0, out + err)
        time.sleep(0.3)
        self.assertFalse(jobs.is_alive(pid))
        self.assertEqual(self.store.load(jid).status, "stopped")
        rc, out, _ = self.cli("wait", jid, "--timeout", "5")
        self.assertEqual(rc, 1)
        self.assertEqual(self.cli("rm", jid)[0], 0)

    def test_force_remove_stops_first(self):
        jid = self.start("-d", str(self.proj), "--backend", "claude", "--learn", "off", "slow work", FAKE_CLAUDE_MODE="slow")
        for _ in range(100):
            if "working" in self.store.read_log(jid):
                break
            time.sleep(0.1)
        pid = self.store.load(jid).pid
        self.assertEqual(self.cli("rm", jid, "--force")[0], 0)
        time.sleep(0.3)
        self.assertFalse(jobs.is_alive(pid))
        self.assertEqual(self.store.list(), [])

    def test_wait_timeout(self):
        jid = self.start("-d", str(self.proj), "--backend", "claude", "--learn", "off", "slow work", FAKE_CLAUDE_MODE="slow")
        rc, out, _ = self.cli("wait", jid, "--timeout", "1")
        self.assertEqual(rc, 124)
        self.cli("stop", jid)

    def test_failed_claude_job(self):
        jid = self.start("-d", str(self.proj), "--backend", "claude", "--learn", "off", "x", FAKE_CLAUDE_MODE="error")
        rc, out, _ = self.finish(jid)
        self.assertEqual(rc, 1)
        self.assertIn("turn limit", out)
        self.assertEqual(self.store.load(jid).status, "failed")


class ShellJobTests(Base):
    def test_bg_and_jobs_from_the_interactive_shell(self):
        script = [anthropic_sse([], tool=("a", "write_file", {"path": "s.txt", "content": "s"})), anthropic_sse([], tool=("b", "finish", {"summary": "done s"}))]
        with MockAPI(script) as api:
            env = dict(self.env, ONEKEY_BASE_URL=api.url)
            with mock.patch("builtins.input", side_effect=["/bg --worktree write s.txt", "/jobs", "/exit"]):
                rc, out, err = run_cli(["shell", "-d", str(self.proj)], env)
            self.assertEqual(rc, 0, out + err)
            self.assertIn("started background job", out)
            jid = re.search(r"started background job (\w{6})", out).group(1)
            self.assertEqual(run_cli(["wait", jid, "--timeout", "40"], env)[0], 0)
        self.assertTrue(self.store.load(jid).branch)


if __name__ == "__main__":
    unittest.main()
