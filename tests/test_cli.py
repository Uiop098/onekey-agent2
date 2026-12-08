import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from onekey import cli

from mock_api import (MockAPI, anthropic_sse, anthropic_text, anthropic_tool, openai_sse, openai_text, openai_tool)

FAKE_ENGINE = str(Path(__file__).with_name("fake_engine.py"))
FAKE_MCP = str(Path(__file__).with_name("fake_mcp.py"))
SECRET = "sk-ant-SUPERSECRETKEYVALUE123456"


def load_json(path):
    with open(path) as fh:
        return json.load(fh)


def run_cli(argv, env, inputs=None):
    out, err = io.StringIO(), io.StringIO()
    patches = [mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)]
    if inputs is not None:
        patches.append(mock.patch("builtins.input", side_effect=inputs))
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        try:
            rc = cli.main(argv)
        except SystemExit as exc:
            rc = exc.code
    return rc, out.getvalue(), err.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.dir = self.root / "proj"
        (self.dir / ".git").mkdir(parents=True)
        self.env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.root / "home"), "ONEKEY_CONFIG": str(self.root / "cfg" / "config.json"),
                    "ONEKEY_DATA": str(self.root / "data"), "ONEKEY_API_KEY": SECRET, "TERM": "dumb", "NO_COLOR": "1",
                    "XDG_CONFIG_HOME": str(self.root / "cfg")}

    def with_url(self, api, **extra):
        return dict(self.env, ONEKEY_BASE_URL=api.url, **extra)

    def run_(self, api, *argv, inputs=None, **extra):
        return run_cli(list(argv), self.with_url(api, **extra), inputs)


class BuiltinAgentTests(Base):
    def test_run_end_to_end_creates_file_and_learns_nothing_for_short_task(self):
        script = [anthropic_sse(["Creating it."], tool=("a", "write_file", {"path": "hello.py", "content": "print('hello')\n"})),
                  anthropic_sse([], tool=("b", "finish", {"summary": "created hello.py"}))]
        with MockAPI(script) as api:
            rc, out, err = self.run_(api, "run", "-d", str(self.dir), "--yes", "create hello.py that prints hello")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((self.dir / "hello.py").read_text(), "print('hello')\n")
        for needle in ("task analysis", "finished", "Creating it.", "+print('hello')", "/undo reverts"):
            self.assertIn(needle, out)
        self.assertNotIn("SUPERSECRETKEYVALUE", out + err)
        self.assertEqual(api.requests[0][1]["x-api-key"], SECRET)
        self.assertIn("Task analysis:", api.requests[0][2]["messages"][0]["content"][0]["text"])
        self.assertEqual(len(api.requests), 2)                    # no reflection call for a 2-step task

    def test_openai_compatible_provider_with_groq_key(self):
        script = [openai_sse([], tool=("c1", "write_file", {"path": "g.txt", "content": "G"})), openai_sse(["all done"])]
        env = dict(self.env, ONEKEY_API_KEY="gsk_groqkey1234567890")
        with MockAPI(script) as api:
            rc, out, err = run_cli(["run", "-d", str(self.dir), "write g.txt"], dict(env, ONEKEY_BASE_URL=api.url + "/openai/v1"))
        self.assertEqual(rc, 0, out + err)
        self.assertTrue((self.dir / "g.txt").exists())
        self.assertEqual(api.requests[0][0], "/openai/v1/chat/completions")
        self.assertEqual(api.requests[0][1]["authorization"], "Bearer gsk_groqkey1234567890")

    def test_review_runs_readonly(self):
        script = [anthropic_tool("write_file", {"path": "x.txt", "content": "no"}, id="a"), anthropic_text("review done")]
        with MockAPI(script) as api:
            rc, out, _ = self.run_(api, "run", "-d", str(self.dir), "review the code")
        self.assertEqual(rc, 0)
        self.assertFalse((self.dir / "x.txt").exists())
        self.assertIn("read-only", out)
        self.assertTrue(api.requests[1][2]["messages"][-1]["content"][0]["is_error"])

    def test_plan_agent_flag_is_read_only_and_hides_write_tools(self):
        with MockAPI([anthropic_text("1. do this\n2. do that")]) as api:
            rc, out, _ = self.run_(api, "run", "-d", str(self.dir), "--agent", "plan", "add a login page")
        self.assertEqual(rc, 0)
        names = {t["name"] for t in api.requests[0][2]["tools"]}
        self.assertNotIn("write_file", names)
        self.assertNotIn("run_command", names)
        self.assertIn("agent: plan", out)
        self.assertIn("1. do this", out)

    def test_unknown_agent_is_a_clean_error(self):
        rc, _, err = run_cli(["run", "-d", str(self.dir), "--agent", "nope", "x"], self.env | {"ONEKEY_BASE_URL": "http://127.0.0.1:1"})
        self.assertEqual(rc, 2)
        self.assertIn("Unknown agent", err)

    def test_ask_mode_decline(self):
        script = [anthropic_tool("write_file", {"path": "n.txt", "content": "n"}, id="a"), anthropic_text("fine")]
        with MockAPI(script) as api:
            rc, out, _ = self.run_(api, "run", "-d", str(self.dir), "--mode", "ask", "add a file n.txt", inputs=["n"])
        self.assertFalse((self.dir / "n.txt").exists())
        self.assertIn("declined", out)

    def test_permission_rules_from_config(self):
        cfg = self.root / "cfg" / "config.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"permissions": [{"tool": "run", "pattern": "echo *", "action": "allow"}]}))
        script = [anthropic_tool("run_command", {"command": "echo hello"}, id="a"), anthropic_text("ran it")]
        with MockAPI(script) as api:
            rc, out, _ = self.run_(api, "run", "-d", str(self.dir), "--mode", "ask", "run echo", inputs=[])   # no prompt allowed
        self.assertEqual(rc, 0, out)
        self.assertFalse(api.requests[1][2]["messages"][-1]["content"][0]["is_error"])

    def test_dry_run_sends_nothing(self):
        with MockAPI([]) as api:
            rc, out, _ = self.run_(api, "run", "-d", str(self.dir), "--dry-run", "fix the login bug")
        self.assertEqual((rc, api.requests), (0, []))
        for needle in ("dry run", "bugfix", "agent build", "learn auto", "context 200000"):
            self.assertIn(needle, out)
        self.assertNotIn("SUPERSECRETKEYVALUE", out)

    def test_preplan_flag_feeds_plan_to_agent(self):
        plan = '{"summary":"add file","steps":["create it"],"files":["p.txt"],"risks":[],"checks":["file exists"]}'
        with MockAPI([anthropic_text(plan), anthropic_text("done")]) as api:
            rc, out, _ = self.run_(api, "run", "-d", str(self.dir), "--preplan", "add p.txt")
        self.assertEqual(rc, 0)
        self.assertIn("Plan      add file", out)
        self.assertIn("1. create it", api.requests[1][2]["messages"][0]["content"][0]["text"])

    def test_provider_error_is_clean(self):
        with MockAPI([(401, {"error": "nope"})]) as api:
            rc, out, err = self.run_(api, "run", "-d", str(self.dir), "--yes", "add x")
        self.assertEqual(rc, 2)
        self.assertIn("401", err)
        self.assertNotIn("Traceback", err)

    def test_no_stream_flag(self):
        with MockAPI([anthropic_text("hello there")]) as api:
            rc, out, _ = self.run_(api, "run", "-d", str(self.dir), "--no-stream", "say hi")
        self.assertNotIn("stream", api.requests[0][2])
        self.assertIn("hello there", out)


class LocalModelTests(Base):
    def test_local_model_needs_no_key_and_is_discovered(self):
        env = {k: v for k, v in self.env.items() if k != "ONEKEY_API_KEY"}
        models = {"data": [{"id": "llama3.1:8b"}, {"id": "qwen2.5-coder:7b"}]}
        with MockAPI([openai_sse(["hi from local"])], models=models) as api:
            rc, out, err = run_cli(["run", "-d", str(self.dir), "--provider", "ollama", "--base-url", api.url + "/v1", "say hi"], env)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("using local model qwen2.5-coder:7b", out)
        self.assertIn("hi from local", out)
        chat = [r for r in api.requests if r[0].endswith("/chat/completions")][0]
        self.assertNotIn("authorization", chat[1])
        self.assertEqual(chat[2]["model"], "qwen2.5-coder:7b")
        self.assertIn("(local)", out)

    def test_model_without_tool_support_falls_back_to_text_tools(self):
        env = {k: v for k, v in self.env.items() if k != "ONEKEY_API_KEY"}
        reject = (400, {"error": {"message": "this model does not support tools"}})
        call = openai_text('Writing it.\n```tool\n{"name": "write_file", "arguments": {"path": "t.txt", "content": "T"}}\n```')
        with MockAPI([reject, call, openai_text("done")]) as api:
            rc, out, err = run_cli(["run", "-d", str(self.dir), "--model", "ollama/tiny", "--base-url", api.url + "/v1", "write t.txt"], env)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((self.dir / "t.txt").read_text(), "T")
        self.assertIn("text-based tools", out)

    def test_unreachable_local_server_gives_a_hint(self):
        env = {k: v for k, v in self.env.items() if k != "ONEKEY_API_KEY"}
        rc, out, err = run_cli(["run", "-d", str(self.dir), "--model", "ollama/x", "--base-url", "http://127.0.0.1:9/v1", "hi"], env)
        self.assertEqual(rc, 2)
        self.assertIn("network error", err)

    def test_models_command_and_providers_listing(self):
        env = {k: v for k, v in self.env.items() if k != "ONEKEY_API_KEY"}
        with MockAPI(models={"data": [{"id": "b-model"}, {"id": "a-model"}]}) as api:
            rc, out, _ = run_cli(["models", "--provider", "ollama", "--base-url", api.url + "/v1"], env)
        self.assertEqual(rc, 0)
        self.assertLess(out.index("a-model"), out.index("b-model"))
        rc, out, _ = run_cli(["models", "--providers"], env)
        for name in ("anthropic", "ollama", "lmstudio", "llamacpp", "vllm", "openrouter"):
            self.assertIn(name, out)

    def test_setup_for_local_provider_skips_key(self):
        env = {k: v for k, v in self.env.items() if k != "ONEKEY_API_KEY"}
        rc, out, _ = run_cli(["setup", "--provider", "ollama"], env)
        self.assertEqual(rc, 0)
        saved = load_json(env["ONEKEY_CONFIG"])
        self.assertEqual((saved["provider"], saved["api_key"]), ("ollama", None))
        self.assertIn("local, no key needed", out)


class SessionAndLearningTests(Base):
    def test_continue_resumes_the_previous_session(self):
        with MockAPI([anthropic_text("first answer"), anthropic_text("second answer")]) as api:
            self.run_(api, "run", "-d", str(self.dir), "first question")
            rc, out, _ = self.run_(api, "run", "-d", str(self.dir), "-c", "second question")
        self.assertIn("resumed session", out)
        msgs = api.requests[1][2]["messages"]
        self.assertEqual(len(msgs), 3)
        self.assertEqual(msgs[1]["role"], "assistant")

    def test_sessions_and_search_commands(self):
        with MockAPI([anthropic_text("The rsync deploy script is deploy.sh")]) as api:
            self.run_(api, "run", "-d", str(self.dir), "how do we deploy with rsync")
        rc, out, _ = run_cli(["sessions", "-d", str(self.dir)], self.env)
        self.assertIn("how do we deploy", out)
        rc, out, _ = run_cli(["search", "rsync", "deploy"], self.env)
        self.assertIn("deploy", out)
        rc, out, _ = run_cli(["search", "zebra"], self.env)
        self.assertIn("nothing found", out)

    def test_memory_commands(self):
        rc, out, _ = run_cli(["memory", "add", "Prefers", "pytest", "over", "unittest", "-d", str(self.dir)], self.env)
        self.assertEqual(rc, 0)
        rc, out, _ = run_cli(["memory", "-d", str(self.dir)], self.env)
        self.assertIn("Prefers pytest over unittest", out)
        rc, out, _ = run_cli(["memory", "add", "key", "sk-abcdefghijklmnopqrstuvwx"], self.env)
        self.assertEqual(rc, 2)
        rc, out, _ = run_cli(["memory", "forget", "pytest", "-d", str(self.dir)], self.env)
        self.assertIn("forgot", out)
        rc, out, _ = run_cli(["memory", "-d", str(self.dir)], self.env)
        self.assertIn("nothing remembered", out)

    def test_remembered_facts_reach_the_model(self):
        run_cli(["memory", "add", "Always use 4-space indentation"], self.env)
        with MockAPI([anthropic_text("ok")]) as api:
            self.run_(api, "run", "-d", str(self.dir), "hello")
        self.assertIn("Always use 4-space indentation", api.requests[0][2]["system"][0]["text"])

    def test_agent_learns_after_substantial_work(self):
        work = [anthropic_tool("list_dir", {}, id=str(i)) for i in range(4)] + [anthropic_text("finished the work")]
        reflect = anthropic_text(json.dumps({"memory": [{"scope": "project", "text": "Run tests with: python -m unittest"}],
                                             "skills": [{"action": "create", "name": "run-the-tests", "description": "Run the test suite", "body": "1. python -m unittest"}]}))
        with MockAPI(work + [reflect]) as api:
            rc, out, _ = self.run_(api, "run", "-d", str(self.dir), "figure out how this project is tested")
        self.assertIn("learned", out)
        rc, out, _ = run_cli(["memory", "-d", str(self.dir)], self.env)
        self.assertIn("python -m unittest", out)
        rc, out, _ = run_cli(["skills", "-d", str(self.dir)], self.env)
        self.assertIn("run-the-tests", out)
        rc, out, _ = run_cli(["skills", "show", "run-the-tests", "-d", str(self.dir)], self.env)
        self.assertIn("1. python -m unittest", out)
        rc, out, _ = run_cli(["skills", "review", "-d", str(self.dir)], self.env)
        self.assertIn("no stale skills", out)
        rc, out, _ = run_cli(["skills", "archive", "run-the-tests", "-d", str(self.dir)], self.env)
        self.assertIn("archived", out)

    def test_learn_off_flag_disables_reflection(self):
        work = [anthropic_tool("list_dir", {}, id=str(i)) for i in range(4)] + [anthropic_text("done")]
        with MockAPI(work) as api:
            self.run_(api, "run", "-d", str(self.dir), "--learn", "off", "explore the project")
        self.assertEqual(len(api.requests), 5)

    def test_agents_md_is_followed(self):
        (self.dir / "AGENTS.md").write_text("Always answer in haiku form.")
        with MockAPI([anthropic_text("ok")]) as api:
            self.run_(api, "run", "-d", str(self.dir), "hello")
        self.assertIn("Always answer in haiku form.", api.requests[0][2]["system"][0]["text"])

    def test_init_command_writes_agents_md(self):
        script = [anthropic_tool("write_file", {"path": "AGENTS.md", "content": "# Project\nRun: make test\n"}, id="w"), anthropic_text("wrote it")]
        with MockAPI(script) as api:
            rc, out, _ = self.run_(api, "init", "-d", str(self.dir))
        self.assertEqual(rc, 0, out)
        self.assertIn("make test", (self.dir / "AGENTS.md").read_text())

    def test_agents_command_lists_builtin_and_custom(self):
        d = self.dir / ".onekey" / "agents"
        d.mkdir(parents=True)
        (d / "docs.md").write_text("---\ndescription: Writes docs\n---\nYou write docs.")
        rc, out, _ = run_cli(["agents", "-d", str(self.dir)], self.env)
        for name in ("build", "plan", "explore", "docs"):
            self.assertIn(name, out)


class UndoTests(Base):
    def test_undo_works_across_processes(self):
        (self.dir / "keep.txt").write_text("original")
        script = [anthropic_tool("edit_file", {"path": "keep.txt", "old": "original", "new": "changed"}, id="a"),
                  anthropic_tool("write_file", {"path": "new.txt", "content": "n"}, id="b"), anthropic_text("done")]
        with MockAPI(script) as api:
            self.run_(api, "run", "-d", str(self.dir), "change things")
        self.assertEqual((self.dir / "keep.txt").read_text(), "changed")
        journal = Path(self.env["ONEKEY_DATA"]) / "undo"
        self.assertTrue(any(journal.iterdir()))
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(next(journal.iterdir()).stat().st_mode), 0o600)
        rc, out, _ = run_cli(["undo", "-d", str(self.dir)], self.env)
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.dir / "keep.txt").read_text(), "original")
        self.assertFalse((self.dir / "new.txt").exists())
        rc, out, _ = run_cli(["undo", "-d", str(self.dir)], self.env)
        self.assertEqual(rc, 1)
        self.assertIn("nothing to undo", out)


class ShellTests(Base):
    def test_shell_flow_with_slash_commands(self):
        script = [anthropic_text("plan: step one"), anthropic_text("second answer")]
        with MockAPI(script) as api:
            rc, out, _ = self.run_(api, "shell", "-d", str(self.dir), inputs=[
                "/plan outline a refactor", "/build", "/mode readonly", "/remember Likes concise output", "/memory", "/skills",
                "/learn off", "and a follow up", "/files", "/bogus", "/exit"])
        self.assertEqual(rc, 0, out)
        self.assertIn("agent: plan", out)
        self.assertIn("agent: build", out)
        self.assertIn("mode: readonly", out)
        self.assertIn("Likes concise output", out)
        self.assertIn("learn: off", out)
        self.assertIn("unknown command /bogus", out)
        first_tools = {t["name"] for t in api.requests[0][2]["tools"]}
        second_tools = {t["name"] for t in api.requests[1][2]["tools"]}
        self.assertNotIn("write_file", first_tools)
        self.assertIn("write_file", second_tools)
        self.assertIn("Likes concise output", api.requests[1][2]["system"][0]["text"])
        self.assertEqual([m["role"] for m in api.requests[1][2]["messages"]][:3], ["user", "assistant", "user"])

    def test_undo_and_diff_in_shell(self):
        (self.dir / "a.txt").write_text("one")
        script = [anthropic_tool("edit_file", {"path": "a.txt", "old": "one", "new": "two"}, id="e"), anthropic_text("edited")]
        with MockAPI(script) as api:
            rc, out, _ = self.run_(api, "shell", "-d", str(self.dir), inputs=["change a.txt", "/diff", "/undo", "/exit"])
        self.assertIn("+two", out)
        self.assertIn("restored a.txt", out)
        self.assertEqual((self.dir / "a.txt").read_text(), "one")

    def test_custom_command_runs_with_arguments_and_agent(self):
        d = self.dir / ".onekey" / "commands"
        d.mkdir(parents=True)
        (d / "review.md").write_text("---\ndescription: Review code\nagent: plan\n---\nReview $ARGUMENTS and report bugs first.")
        with MockAPI([anthropic_text("bugs: none")]) as api:
            rc, out, _ = self.run_(api, "shell", "-d", str(self.dir), inputs=["/review src/app.py", "/exit"])
        self.assertIn("Review src/app.py and report bugs first.", api.requests[0][2]["messages"][0]["content"][0]["text"])
        self.assertNotIn("write_file", {t["name"] for t in api.requests[0][2]["tools"]})
        self.assertIn("agent: build", out)           # the shell stays on its own agent afterwards

    def test_model_switch_in_shell(self):
        with MockAPI([anthropic_text("a")], models={"data": [{"id": "m"}]}) as api:
            rc, out, _ = self.run_(api, "shell", "-d", str(self.dir), inputs=["/model anthropic/claude-other", "/model", "/exit"])
        self.assertIn("model: anthropic/claude-other", out)

    def test_ctrl_d_exits_cleanly(self):
        with MockAPI([]) as api:
            rc, out, _ = self.run_(api, "shell", "-d", str(self.dir), inputs=[EOFError()])
        self.assertEqual(rc, 0)

    def test_no_args_opens_shell(self):
        with MockAPI([]) as api:
            rc, out, _ = run_cli([], self.with_url(api), inputs=["/exit"])
        self.assertEqual(rc, 0)
        self.assertIn("onekey", out)


class PipeTests(Base):
    def test_closed_pipe_exits_quietly(self):
        import subprocess
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).parent.parent / "src"), ONEKEY_CONFIG=self.env["ONEKEY_CONFIG"],
                   ONEKEY_DATA=self.env["ONEKEY_DATA"], HOME=self.env["HOME"], NO_COLOR="1")
        out = subprocess.run(f"{sys.executable} -m onekey models --providers | head -1", shell=True, env=env, capture_output=True, text=True)
        self.assertEqual(out.stderr, "")
        self.assertTrue(out.stdout.strip())


class AnalyzeAndMiscTests(Base):
    def test_analyze_command_local(self):
        rc, out, _ = run_cli(["analyze", "-d", str(self.dir), "fix", "the", "crash"], self.env)
        self.assertEqual(rc, 0)
        self.assertIn("bugfix", out)

    def test_missing_key_is_a_clean_error(self):
        env = {k: v for k, v in self.env.items() if k != "ONEKEY_API_KEY"}
        rc, _, err = run_cli(["run", "-d", str(self.dir), "x"], env)
        self.assertEqual(rc, 2)
        self.assertIn("No API key", err)

    def test_setup_and_config(self):
        rc, out, _ = run_cli(["setup", "--no-store-key"], self.env)
        self.assertEqual(rc, 0)
        saved = load_json(self.env["ONEKEY_CONFIG"])
        self.assertEqual((saved["api_key"], saved["provider"]), (None, "anthropic"))
        self.assertNotIn("SUPERSECRETKEYVALUE", out)
        env = {k: v for k, v in self.env.items() if k != "ONEKEY_API_KEY"}
        run_cli(["setup", "--key", "gsk_abcdefghijklmnop"], env)
        saved = load_json(env["ONEKEY_CONFIG"])
        self.assertEqual((saved["provider"], saved["api_key"]), ("groq", "gsk_abcdefghijklmnop"))
        rc, out, _ = run_cli(["config"], env)
        self.assertNotIn("abcdefghijklmnop", out)

    def test_doctor_ping_ok_and_fail(self):
        with MockAPI([anthropic_text("ok")]) as api:
            rc, out, _ = run_cli(["doctor", "--ping", "--base-url", api.url], self.env)
        self.assertEqual(rc, 0, out)
        self.assertIn("answered 'ok'", out)
        self.assertNotIn("SUPERSECRETKEYVALUE", out)
        with MockAPI([(401, {"error": "bad"})]) as api:
            rc, out, _ = run_cli(["doctor", "--ping", "--base-url", api.url], self.env)
        self.assertEqual(rc, 1)
        rc, out, _ = run_cli(["doctor"], {k: v for k, v in self.env.items() if k != "ONEKEY_API_KEY"})
        self.assertEqual(rc, 1)
        self.assertIn("FAIL", out)

    def test_doctor_ping_for_local_model_lists_models(self):
        env = {k: v for k, v in self.env.items() if k != "ONEKEY_API_KEY"}
        env["ONEKEY_PROVIDER"] = "ollama"
        with MockAPI([openai_text("ok")], models={"data": [{"id": "qwen2.5-coder:7b"}]}) as api:
            rc, out, _ = run_cli(["doctor", "--ping", "--base-url", api.url + "/v1"], env)
        self.assertEqual(rc, 0, out)
        self.assertIn("qwen2.5-coder:7b", out)
        self.assertIn("not needed (local model)", out)

    def test_tasks_listing_and_scaffold_notes(self):
        rc, out, _ = run_cli(["tasks"], self.env)
        for name in ("fix-bugs", "review", "scaffold"):
            self.assertIn(name, out)
        rc, _, err = run_cli(["do", "scaffold", "-d", str(self.dir)], self.env)
        self.assertEqual(rc, 2)

    def test_do_review_is_readonly(self):
        with MockAPI([anthropic_text("report")]) as api:
            rc, out, _ = self.run_(api, "do", "review", "-d", str(self.dir))
        self.assertEqual(rc, 0)
        self.assertIn("Mode      readonly", out)

    def test_mcp_add_list_remove_and_agent_uses_tool(self):
        rc, out, _ = run_cli(["mcp", "add", "fake", sys.executable, FAKE_MCP], self.env)
        self.assertEqual(rc, 0, out)
        rc, out, _ = run_cli(["mcp", "-d", str(self.dir)], self.env)
        self.assertIn("fake", out)
        self.assertIn("echo", out)
        script = [anthropic_tool("mcp__fake__echo", {"text": "hi"}, id="m"), anthropic_text("tool said hi")]
        with MockAPI(script) as api:
            rc, out, _ = self.run_(api, "run", "-d", str(self.dir), "use the echo tool")
        self.assertEqual(rc, 0, out)
        self.assertIn("mcp__fake__echo", {t["name"] for t in api.requests[0][2]["tools"]})
        self.assertEqual(api.requests[1][2]["messages"][-1]["content"][0]["content"], "echo: hi")
        rc, out, _ = run_cli(["mcp", "remove", "fake"], self.env)
        self.assertEqual(rc, 0)

    def test_profiles_isolate_data(self):
        env = {k: v for k, v in self.env.items() if k not in ("ONEKEY_DATA", "ONEKEY_CONFIG")}
        env["XDG_DATA_HOME"] = str(self.root / "xdg-data")
        run_cli(["memory", "add", "work profile fact"], dict(env, ONEKEY_PROFILE="work"))
        rc, out, _ = run_cli(["memory"], dict(env, ONEKEY_PROFILE="work"))
        self.assertIn("work profile fact", out)
        rc, out, _ = run_cli(["memory"], dict(env, ONEKEY_PROFILE="home"))
        self.assertIn("nothing remembered", out)


class ExternalBackendTests(Base):
    def fake_bin(self, name):
        bindir = self.root / "bin"
        bindir.mkdir(exist_ok=True)
        exe = bindir / name
        exe.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                       "json.dump({'argv': sys.argv[1:], 'cwd': os.getcwd(), 'key': os.environ.get('ANTHROPIC_API_KEY')}, "
                       "open(os.environ['FAKE_OUT'], 'w'))\n")
        exe.chmod(0o755)
        return bindir

    def test_opencode_delegation(self):
        out_file = self.root / "out.json"
        env = dict(self.env, PATH=str(self.fake_bin("opencode")) + os.pathsep + self.env["PATH"], FAKE_OUT=str(out_file))
        rc, _, err = run_cli(["run", "--backend", "opencode", "-d", str(self.dir), "fix the bug"], env)
        self.assertEqual(rc, 0, err)
        rec = load_json(out_file)
        self.assertEqual(rec["argv"], ["run", "fix the bug", "--model", "anthropic/claude-sonnet-4-6"])
        self.assertEqual(rec["key"], SECRET)
        self.assertEqual(os.path.realpath(rec["cwd"]), os.path.realpath(self.dir))

    def test_hermes_delegation_and_dry_run_masks_key(self):
        out_file = self.root / "out.json"
        env = dict(self.env, PATH=str(self.fake_bin("hermes")) + os.pathsep + self.env["PATH"], FAKE_OUT=str(out_file))
        rc, out, _ = run_cli(["run", "--backend", "hermes", "-d", str(self.dir), "--dry-run", "do it"], env)
        self.assertEqual(rc, 0)
        self.assertIn("chat -q", out)
        self.assertNotIn("SUPERSECRETKEYVALUE", out)
        rc, _, _ = run_cli(["run", "--backend", "hermes", "-d", str(self.dir), "do it"], env)
        self.assertEqual(load_json(out_file)["argv"], ["chat", "-q", "do it"])

    def test_missing_external_agent_is_a_clean_error(self):
        rc, _, err = run_cli(["run", "--backend", "opencode", "-d", str(self.dir), "x"], self.env)
        self.assertEqual(rc, 2)
        self.assertIn("not installed", err)

    def test_generic_engine_backend(self):
        rec = self.root / "rec.json"
        env = dict(self.env, ONEKEY_ENGINE=f"{sys.executable} {FAKE_ENGINE}", FAKE_ENGINE_OUT=str(rec))
        rc, _, _ = run_cli(["run", "--backend", "engine", "-d", str(self.dir), "add tests"], env)
        self.assertEqual(rc, 0)
        data = load_json(rec)
        self.assertEqual(data["env"]["ANTHROPIC_API_KEY"], SECRET)
        self.assertNotIn("ONEKEY_API_KEY", data["env"])
        self.assertIn("Ground rules", data["argv"][-1])

    def test_doctor_reports_external_agents(self):
        env = dict(self.env, PATH=str(self.fake_bin("hermes")) + os.pathsep + self.env["PATH"])
        rc, out, _ = run_cli(["doctor"], env)
        self.assertIn("hermes", out)
        self.assertIn("found at", out)


if __name__ == "__main__":
    unittest.main()
