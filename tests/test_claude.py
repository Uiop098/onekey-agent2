import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from onekey import claude_harness as ch
from onekey.ui import UI

from mock_api import MockAPI, anthropic_text

HERE = Path(__file__).parent
SRC = str(HERE.parent / "src")
SECRET = "sk-ant-SUPERSECRETKEYVALUE123456"


def make_fake_claude(bindir: Path) -> Path:
    bindir.mkdir(parents=True, exist_ok=True)
    exe = bindir / "claude"
    exe.write_text(f"#!{sys.executable}\n" + (HERE / "fake_claude.py").read_text())
    exe.chmod(0o755)
    return exe


def run_cli(argv, env):
    from onekey import cli
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as exc:
            rc = exc.code
    return rc, out.getvalue(), err.getvalue()


class UnitTests(unittest.TestCase):
    def test_version_parsing(self):
        self.assertEqual(ch.parse_version("2.1.205 (Claude Code)"), (2, 1, 205))
        self.assertIsNone(ch.parse_version("garbage"))

    def test_permission_mapping(self):
        rules = [{"tool": "run", "pattern": "git push*", "action": "deny"}, {"tool": "run", "pattern": "make deploy*", "action": "allow"},
                 {"tool": "write", "pattern": "*.env", "action": "deny"}]
        mode, allowed, disallowed = ch.map_permissions("auto", rules)
        self.assertEqual(mode, "acceptEdits")
        self.assertIn("Bash(make deploy *)", allowed)
        self.assertIn("Bash(python3 -m unittest *)", allowed)
        self.assertEqual(disallowed, ["Bash(git push *)"])
        self.assertEqual(ch.map_permissions("ask", [])[0], "default")
        self.assertEqual(ch.map_permissions("readonly", [])[0], "plan")
        self.assertEqual(ch.map_permissions("auto", [], readonly_agent=True)[0], "plan")
        self.assertEqual(ch.map_permissions("auto", [], override="auto")[0], "auto")
        with self.assertRaises(ch.HarnessError):
            ch.map_permissions("auto", [], override="yolo")
        self.assertEqual(ch._claude_pattern("git status*"), "git status *")
        self.assertEqual(ch._claude_pattern("ls *"), "ls *")

    def test_command_layout_keeps_variadic_flags_away_from_prompt(self):
        cmd = ch.build_command("claude", "fix it", permission_mode="acceptEdits", allowed=["Bash(a *)", "Bash(b *)"], disallowed=["Bash(c *)"],
                               max_turns=7, max_budget=2.5, append_system="CTX", model="sonnet", continue_=True,
                               unattended=True, version=(2, 1, 300), add_dirs=["../lib"])
        self.assertEqual(cmd[:3], ["claude", "-p", "fix it"])
        self.assertEqual(cmd[-3:], ["--output-format", "stream-json", "--verbose"])          # a fixed flag ends the list
        i = cmd.index("--allowedTools")
        self.assertEqual(cmd[i:i + 3], ["--allowedTools", "Bash(a *)", "Bash(b *)"])
        self.assertEqual(cmd[cmd.index("--max-turns") + 1], "7")
        self.assertIn("--permission-prompts", cmd)
        self.assertIn("--continue", cmd)
        self.assertEqual(cmd[cmd.index("--append-system-prompt") + 1], "CTX")

    def test_prompts_starting_with_dash_and_old_versions(self):
        self.assertEqual(ch.build_command("claude", "-rf style", unattended=True, version=(2, 1, 100))[2], "Task: -rf style")
        self.assertNotIn("--permission-prompts", ch.build_command("claude", "x", unattended=True, version=(2, 1, 100)))
        self.assertNotIn("--permission-prompts", ch.build_command("claude", "x", unattended=False, version=(2, 1, 300)))
        cmd = ch.build_command("claude", "x", session="abc-123")
        self.assertEqual(cmd[cmd.index("--resume") + 1], "abc-123")

    def test_environment_scrubbing_keeps_only_claude_auth(self):
        base = {"PATH": "/bin", "HOME": "/h", "OPENAI_API_KEY": "x", "GITHUB_TOKEN": "y", "CLAUDE_CODE_OAUTH_TOKEN": "oauth", "ONEKEY_API_KEY": "z"}
        env = ch.harness_env(base, "sk-ant-key")
        self.assertEqual(set(env), {"PATH", "HOME", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"})

    def test_context_block(self):
        from onekey.skills import Skill
        text = ch.context_block("About the user:\n- likes tabs", {"ship": Skill("ship", "Release steps", "b", Path("/x/ship/SKILL.md"), "user")})
        self.assertIn("likes tabs", text)
        self.assertIn("ship: Release steps  (read /x/ship/SKILL.md when relevant)", text)
        self.assertEqual(ch.context_block("", {}), "")

    def test_event_handling_builds_neutral_messages(self):
        res, names, buf = ch.HarnessResult(), {}, io.StringIO()
        ui = UI(out=buf, color=False, unicode_ok=False)
        events = [
            {"type": "system", "subtype": "init", "session_id": "S1", "model": "m"},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}, {"type": "tool_use", "id": "a", "name": "Edit", "input": {"file_path": "/w/src/x.py"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a", "content": [{"type": "text", "text": "edited"}]}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b", "name": "Bash", "input": {"command": "pytest"}}]}},
            {"type": "result", "subtype": "success", "result": "done it", "session_id": "S1", "total_cost_usd": 0.5, "num_turns": 3},
            {"type": "something-new", "x": 1},
        ]
        for ev in events:
            ch.handle_event(ev, res, ui, "/w", names)
        self.assertEqual((res.finished, res.summary, res.session_id, res.cost_usd, res.turns), (True, "done it", "S1", 0.5, 3))
        self.assertEqual((res.changed, res.commands, res.steps), (["src/x.py"], 1, 2))
        self.assertEqual(res.messages[0]["tool_calls"][0].name, "Edit")
        self.assertEqual(res.messages[1]["results"][0]["name"], "Edit")
        out = buf.getvalue()
        self.assertIn("Edit", out)
        self.assertIn("/w/src/x.py", out)

    def test_error_result_is_not_finished(self):
        res = ch.HarnessResult()
        ch.handle_event({"type": "result", "subtype": "error_max_turns", "is_error": True}, res, None, ".", {})
        self.assertFalse(res.finished)
        self.assertTrue(res.is_error)


class RunStreamTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.exe = str(make_fake_claude(self.root / "bin"))
        self.ui = UI(out=io.StringIO(), color=False, unicode_ok=False)

    def run_it(self, mode="ok", timeout=None):
        env = dict(os.environ, FAKE_CLAUDE_MODE=mode)
        cmd = ch.build_command(self.exe, "do it")
        return ch.run_stream(cmd, env, str(self.root), self.ui, "do it", timeout)

    def test_success(self):
        res = self.run_it()
        self.assertTrue(res.finished)
        self.assertEqual(res.summary, "Created claude_made.txt and verified it.")
        self.assertEqual(res.changed, ["claude_made.txt"])
        self.assertEqual((res.steps, res.commands), (4, 2))
        self.assertEqual(res.session_id, "11111111-2222-3333-4444-555555555555")
        self.assertIn("claude_made.txt", self.ui.out.getvalue())
        self.assertIn("permission denied", self.ui.out.getvalue())

    def test_error_result(self):
        res = self.run_it("error")
        self.assertFalse(res.finished)
        self.assertEqual(res.subtype, "error_max_turns")

    def test_crash_without_result_reports_the_output(self):
        res = self.run_it("crash")
        self.assertFalse(res.finished)
        self.assertEqual(res.returncode, 3)
        self.assertIn("something exploded", res.summary)

    def test_timeout_kills_the_process(self):
        res = self.run_it("slow", timeout=1)
        self.assertFalse(res.finished)

    def test_missing_binary(self):
        with self.assertRaises(ch.HarnessError):
            ch.run_stream(["/nonexistent/claude"], {}, str(self.root), self.ui, "x")


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.proj = self.root / "proj"
        (self.proj / ".git").mkdir(parents=True)
        (self.proj / "README.md").write_text("# demo")
        self.bin = self.root / "bin"
        make_fake_claude(self.bin)
        self.rec = self.root / "rec.json"
        self.env = {"PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""), "HOME": str(self.root / "home"),
                    "ONEKEY_CONFIG": str(self.root / "cfg" / "config.json"), "ONEKEY_DATA": str(self.root / "data"),
                    "TERM": "dumb", "NO_COLOR": "1", "PYTHONPATH": SRC, "FAKE_CLAUDE_OUT": str(self.rec),
                    "GITHUB_TOKEN": "ghp_shouldneverreachclaude1234567890"}

    def argv(self):
        return json.loads(self.rec.read_text())

    def test_end_to_end_with_memory_injection_and_secret_scrubbing(self):
        run_cli(["memory", "add", "Prefers tabs over spaces"], self.env)
        env = dict(self.env, ONEKEY_API_KEY=SECRET)
        rc, out, err = run_cli(["run", "--backend", "claude", "-d", str(self.proj), "--learn", "off", "add a note file"], env)
        self.assertEqual(rc, 0, out + err)
        rec = self.argv()
        a = rec["argv"]
        self.assertEqual(a[a.index("--permission-mode") + 1], "acceptEdits")
        self.assertIn("Prefers tabs over spaces", a[a.index("--append-system-prompt") + 1])
        self.assertEqual(a[-3:], ["--output-format", "stream-json", "--verbose"])
        self.assertIn("Ground rules", a[a.index("-p") + 1])
        self.assertEqual(rec["env"], {"ANTHROPIC_API_KEY": SECRET})                  # GITHUB_TOKEN etc. were scrubbed
        self.assertEqual(os.path.realpath(rec["cwd"]), os.path.realpath(self.proj))
        for needle in ("claude code harness", "task analysis", "Write", "finished", "Created claude_made.txt",
                       "claude --resume 11111111-2222-3333-4444-555555555555", "$0.0123"):
            self.assertIn(needle, out)
        self.assertNotIn("SUPERSECRETKEYVALUE", out + err)
        self.assertTrue((self.proj / "claude_made.txt").exists())

    def test_runs_without_any_api_key_using_claudes_own_login(self):
        rc, out, err = run_cli(["run", "--backend", "claude", "-d", str(self.proj), "do a thing"], self.env)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.argv()["env"], {})

    def test_session_is_searchable_afterwards(self):
        run_cli(["run", "--backend", "claude", "-d", str(self.proj), "refactor the zebra module"], self.env)
        rc, out, _ = run_cli(["search", "zebra"], self.env)
        self.assertIn("zebra", out)

    def test_learning_loop_runs_on_claude_results(self):
        reflect = anthropic_text(json.dumps({"memory": [{"scope": "project", "text": "Notes live in claude_made.txt"}], "skills": []}))
        with MockAPI([reflect]) as api:
            env = dict(self.env, ONEKEY_API_KEY=SECRET, ONEKEY_BASE_URL=api.url)
            rc, out, err = run_cli(["run", "--backend", "claude", "-d", str(self.proj), "make the note file"], env)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("learned", out)
        rc, out, _ = run_cli(["memory", "-d", str(self.proj)], self.env)
        self.assertIn("Notes live in claude_made.txt", out)

    def test_permission_modes(self):
        def mode_for(*extra):
            run_cli(["run", "--backend", "claude", "-d", str(self.proj), "--learn", "off", *extra, "x"], self.env)
            a = self.argv()["argv"]
            return a[a.index("--permission-mode") + 1]
        self.assertEqual(mode_for("--agent", "plan"), "plan")
        self.assertEqual(mode_for("--mode", "ask"), "default")
        self.assertEqual(mode_for("--mode", "readonly"), "plan")
        self.assertEqual(mode_for("--claude-permission", "bypassPermissions"), "bypassPermissions")
        self.assertEqual(mode_for(), "acceptEdits")

    def test_review_task_runs_in_plan_mode(self):
        run_cli(["do", "review", "--backend", "claude", "-d", str(self.proj), "--learn", "off"], self.env)
        a = self.argv()["argv"]
        self.assertEqual(a[a.index("--permission-mode") + 1], "plan")

    def test_budget_turns_and_model_flags(self):
        run_cli(["run", "--backend", "claude", "-d", str(self.proj), "--learn", "off", "--max-turns", "6", "--max-budget-usd", "1.5",
                 "--model", "anthropic/claude-opus-4", "x"], self.env)
        a = self.argv()["argv"]
        self.assertEqual(a[a.index("--max-turns") + 1], "6")
        self.assertEqual(a[a.index("--max-budget-usd") + 1], "1.5")
        self.assertEqual(a[a.index("--model") + 1], "claude-opus-4")

    def test_permission_rules_are_translated(self):
        cfg = self.root / "cfg" / "config.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"permissions": [{"tool": "run", "pattern": "git push*", "action": "deny"}]}))
        run_cli(["run", "--backend", "claude", "-d", str(self.proj), "--learn", "off", "x"], self.env)
        a = self.argv()["argv"]
        self.assertEqual(a[a.index("--disallowedTools") + 1], "Bash(git push *)")

    def test_failed_run_exit_code(self):
        rc, out, _ = run_cli(["run", "--backend", "claude", "-d", str(self.proj), "x"], dict(self.env, FAKE_CLAUDE_MODE="error"))
        self.assertEqual(rc, 1)
        self.assertIn("turn limit", out)
        self.assertNotIn("/undo", out)               # onekey's undo journal does not cover Claude Code's edits

    def test_dry_run_shows_command_without_running_or_leaking(self):
        run_cli(["memory", "add", "Likes short answers"], self.env)
        env = dict(self.env, ONEKEY_API_KEY=SECRET)
        rc, out, _ = run_cli(["run", "--backend", "claude", "-d", str(self.proj), "--dry-run", "x"], env)
        self.assertEqual(rc, 0)
        self.assertFalse(self.rec.exists())
        self.assertIn("<append-system-prompt:", out)
        self.assertIn("--permission-mode acceptEdits", out)
        self.assertNotIn("SUPERSECRETKEYVALUE", out)
        self.assertNotIn("Likes short answers", out)

    def test_claude_missing_is_a_clean_error(self):
        env = dict(self.env, PATH="/usr/bin:/bin")
        rc, _, err = run_cli(["run", "--backend", "claude", "-d", str(self.proj), "x"], env)
        self.assertEqual(rc, 2)
        self.assertIn("not installed", err)

    def test_doctor_reports_claude_code(self):
        rc, out, _ = run_cli(["doctor"], dict(self.env, ONEKEY_API_KEY=SECRET))
        self.assertIn("claude code : found", out)
        self.assertIn("2.1.300", out)
        self.assertIn("logged in", out)
        rc, out, _ = run_cli(["doctor"], dict(self.env, ONEKEY_API_KEY=SECRET, FAKE_CLAUDE_LOGGED_IN="0"))
        self.assertIn("not logged in", out)


if __name__ == "__main__":
    unittest.main()
