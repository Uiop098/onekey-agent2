import ast
import contextlib
import hashlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from onekey import cwai, engine, providers
from onekey.providers import resolve

from mock_api import MockAPI

HERE = Path(__file__).parent
SRC = HERE.parent / "src" / "onekey"
RUNNER = SRC / "cwai_runner.py"
STUB = HERE / "fake_cwai.py"
SECRET = "sk-ant-SUPERSECRETKEYVALUE123456"


def run_cli(argv, env, inputs=None):
    from onekey import cli
    out, err = io.StringIO(), io.StringIO()
    patches = [mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)]
    if inputs is not None:
        patches.append(mock.patch("builtins.input", side_effect=inputs))
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        try:
            rc = cli.main(list(argv))
        except SystemExit as exc:
            rc = exc.code
    return rc, out.getvalue(), err.getvalue()


class ContractTests(unittest.TestCase):
    """The bundled script is the real thing; these tests read it (without running it) to make sure onekey's hooks still fit."""

    @classmethod
    def setUpClass(cls):
        cls.source = cwai.VENDORED.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)
        cls.funcs = {n.name: n for n in cls.tree.body if isinstance(n, ast.FunctionDef)}

    def test_bundled_file_is_the_unmodified_original(self):
        notice = (SRC / "vendor" / "NOTICE.md").read_text()
        digest = hashlib.sha256(cwai.VENDORED.read_bytes()).hexdigest()
        self.assertIn(digest, notice)
        blob = subprocess.run(["git", "hash-object", str(cwai.VENDORED)], capture_output=True, text=True).stdout.strip()
        self.assertIn(blob, notice)
        self.assertEqual(blob, "6537a0955b8eb564f065514d0ff5cf91ea5cb845")

    def test_hooks_the_runner_replaces_exist_with_the_expected_shape(self):
        for name in ("ensure_ai_ready", "choose_startup_mode", "print_banner", "main", "get_api_key_for"):
            self.assertIn(name, self.funcs, name)
        self.assertEqual([a.arg for a in self.funcs["ensure_ai_ready"].args.args], ["session"])
        self.assertEqual(self.funcs["choose_startup_mode"].args.args, [])
        self.assertGreaterEqual(len(self.funcs["print_banner"].args.args), 2)
        self.assertEqual(self.funcs["main"].args.args, [])

    def test_session_fields_the_runner_fills_are_the_ones_the_script_uses(self):
        keys = {n.slice.value for n in ast.walk(self.funcs["ensure_ai_ready"]) if isinstance(n, ast.Subscript)
                and isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, str)}
        self.assertTrue({"provider_key", "provider", "api_key", "model"} <= keys, keys)
        self.assertIn("get_api_key_for", {n.func.id for n in ast.walk(self.funcs["ensure_ai_ready"]) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)})

    def test_provider_table_has_everything_onekey_maps_to(self):
        node = next(n for n in self.tree.body if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "PROVIDERS" for t in n.targets))
        keys = {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
        self.assertTrue(set(cwai.PROVIDER_MAP.values()) | {"custom"} <= keys, keys)
        table = ast.literal_eval(node.value)
        for key in set(cwai.PROVIDER_MAP.values()) | {"custom"}:
            self.assertTrue({"name", "env_var", "endpoint", "type"} <= set(table[key]), key)
        self.assertEqual(table["custom"]["type"], "openai")                      # custom endpoints speak chat/completions

    def test_the_script_is_importable_without_running(self):
        self.assertTrue(any(isinstance(n, ast.If) and "__main__" in ast.dump(n.test) for n in self.tree.body))

    def test_dependency_list_matches_what_the_script_installs(self):
        for module, package in cwai.REQUIRED:
            self.assertIn(package, self.source, package)


class UnitTests(unittest.TestCase):
    def test_find_script_order(self):
        self.assertEqual(cwai.find_script(), cwai.VENDORED)
        self.assertEqual(cwai.find_script(str(STUB)), STUB)
        self.assertIsNone(cwai.find_script("/no/such/script.py"))
        with mock.patch.dict(os.environ, {"ONEKEY_CWAI": str(STUB)}):
            self.assertEqual(cwai.find_script(), STUB)

    def test_missing_deps(self):
        self.assertEqual(cwai.missing_deps(lambda m: object()), [])
        self.assertEqual(cwai.missing_deps(lambda m: None if m in ("telebot", "flask") else object()), ["flask", "pyTelegramBotAPI"])
        def boom(m):
            raise ImportError
        self.assertEqual(len(cwai.missing_deps(boom)), len(cwai.REQUIRED))

    def test_installing_dependencies_needs_consent(self):
        said = []
        calls = []
        run = lambda cmd, **kw: (calls.append(cmd), subprocess.CompletedProcess(cmd, 0, "", ""))[1]
        cwai.ensure_deps(said.append, None, missing=[], run=run)
        self.assertEqual(calls, [])
        with self.assertRaises(engine.EngineError) as ctx:
            cwai.ensure_deps(said.append, None, missing=["flask"], run=run)               # no way to ask: do not install
        self.assertIn("pip install flask", str(ctx.exception))
        with self.assertRaises(engine.EngineError):
            cwai.ensure_deps(said.append, lambda q: False, missing=["flask"], run=run)    # asked, declined
        self.assertEqual(calls, [])
        cwai.ensure_deps(said.append, lambda q: True, missing=["flask", "requests"], run=run)
        self.assertEqual(calls[0][-3:], ["install", "flask", "requests"])
        cwai.ensure_deps(said.append, None, auto=True, missing=["x"], run=run)
        self.assertEqual(len(calls), 2)
        bad = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "no network\n")
        with self.assertRaises(engine.EngineError) as ctx:
            cwai.ensure_deps(said.append, None, auto=True, missing=["x"], run=bad)
        self.assertIn("no network", str(ctx.exception))

    def settings(self, env, **kw):
        return cwai.settings(resolve({}, env=env, **kw))

    def test_provider_mapping(self):
        s = self.settings({"ONEKEY_API_KEY": SECRET})
        self.assertEqual((s["provider"], s["model"], s["endpoint"], s["key"]), ("anthropic", "claude-sonnet-4-6", "", SECRET))
        self.assertEqual(self.settings({"GOOGLE_API_KEY": "AIzaK"})["provider"], "gemini")
        for env, expected in (({"OPENAI_API_KEY": "sk-o"}, "openai"), ({"GROQ_API_KEY": "gsk_k"}, "groq"), ({"OPENROUTER_API_KEY": "sk-or-k"}, "openrouter")):
            self.assertEqual(self.settings(env)["provider"], expected)

    def test_everything_else_goes_through_the_custom_openai_provider(self):
        s = self.settings({"XAI_API_KEY": "xai-k"})
        self.assertEqual((s["provider"], s["endpoint"], s["label"]), ("custom", "https://api.x.ai/v1/chat/completions", "xai (via onekey)"))
        s = self.settings({}, provider_override="ollama", model_override="qwen2.5-coder:7b")
        self.assertEqual((s["provider"], s["model"], s["key"], s["endpoint"]), ("custom", "qwen2.5-coder:7b", "none", "http://localhost:11434/v1/chat/completions"))
        s = self.settings({"OPENAI_API_KEY": "sk-o"}, base_url_override="https://gateway.example/v1")     # a gateway in front of OpenAI
        self.assertEqual((s["provider"], s["endpoint"]), ("custom", "https://gateway.example/v1/chat/completions"))
        s = self.settings({"ANTHROPIC_API_KEY": SECRET}, base_url_override="https://proxy.example")
        self.assertEqual((s["provider"], s["endpoint"]), ("anthropic", "https://proxy.example/v1/messages"))
        self.assertEqual(cwai.settings(None), None)

    def test_plain_http_to_a_public_host_is_refused_with_a_key(self):
        pub = {"provider": "custom", "model": "m", "endpoint": "http://api.example.com/v1/chat/completions", "key": "k", "label": ""}
        with self.assertRaises(engine.EngineError):
            cwai.check_endpoint(pub)
        cwai.check_endpoint(dict(pub, key="none"))                                          # nothing to leak
        cwai.check_endpoint(dict(pub, endpoint="http://192.168.1.5:8000/v1/chat/completions"))
        cwai.check_endpoint(dict(pub, endpoint="http://localhost:11434/v1/chat/completions"))
        cwai.check_endpoint(None)

    def test_launch_command_keeps_the_key_out_of_argv_and_onekey_variables_out_of_the_child(self):
        conf = {"provider": "anthropic", "model": "m", "endpoint": "", "key": SECRET, "label": ""}
        cmd, env = cwai.build_launch(conf, STUB, "ai-only", base_env={"PATH": "/bin", "ONEKEY_API_KEY": "leak", "ONEKEY_BASE_URL": "x", "HOME": "/h"})
        self.assertNotIn(SECRET, " ".join(cmd))
        self.assertEqual(cmd[1:], [str(RUNNER), str(STUB)])
        self.assertEqual(env["ONEKEY_CWAI_KEY"], SECRET)
        self.assertEqual(env["ONEKEY_CWAI_START"], "ai_only")
        self.assertNotIn("ONEKEY_API_KEY", env)
        self.assertNotIn("ONEKEY_BASE_URL", env)
        self.assertEqual((env["PATH"], env["HOME"]), ("/bin", "/h"))
        cmd, env = cwai.build_launch(None, STUB, "menu", base_env={})
        self.assertEqual(env, {"ONEKEY_CWAI_START": "menu"})

    def test_ctrl_c_is_left_to_the_tui_while_it_runs(self):
        seen = {}
        def fake_run(cmd, **kw):
            seen["handler"] = signal.getsignal(signal.SIGINT)
            return subprocess.CompletedProcess(cmd, 7)
        before = signal.getsignal(signal.SIGINT)
        self.assertEqual(cwai.launch(["x"], {}, ".", run=fake_run), 7)
        self.assertEqual(seen["handler"], signal.SIG_IGN)
        self.assertEqual(signal.getsignal(signal.SIGINT), before)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / "out.json"

    def run_runner(self, script=STUB, **env):
        full = {k: v for k, v in os.environ.items() if not k.startswith(("ONEKEY", "ANTHROPIC", "OMNIROUTE", "GEMINI"))}
        full.update(FAKE_CWAI_OUT=str(self.out), **env)
        proc = subprocess.run([sys.executable, str(RUNNER), str(script)], capture_output=True, text=True, env=full, cwd=self.tmp.name)
        return proc, (json.loads(self.out.read_text()) if self.out.exists() else None)

    def test_hooks_are_swapped_so_the_tui_opens_connected(self):
        proc, rec = self.run_runner(ONEKEY_CWAI_PROVIDER="anthropic", ONEKEY_CWAI_MODEL="claude-x", ONEKEY_CWAI_KEY=SECRET, ONEKEY_CWAI_START="chat")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("stub TUI ran", proc.stdout)
        self.assertEqual(rec["mode"], "chat")                                        # the start menu was skipped
        s = rec["session"]
        self.assertEqual((s["provider_key"], s["api_key"], s["model"]), ("anthropic", SECRET, "claude-x"))
        self.assertEqual(s["provider"]["name"], "Anthropic")
        self.assertEqual(rec["calls"], [["banner", "Anthropic", "claude-x"]])      # neither original prompt ran
        self.assertEqual(rec["argv"], [str(STUB)])

    def test_the_key_leaves_the_environment_but_the_providers_own_variable_is_set(self):
        proc, rec = self.run_runner(ONEKEY_CWAI_PROVIDER="anthropic", ONEKEY_CWAI_MODEL="m", ONEKEY_CWAI_KEY=SECRET, ONEKEY_CWAI_START="chat")
        self.assertNotIn("ONEKEY_CWAI_KEY", rec["env"])
        self.assertEqual(rec["env"]["ANTHROPIC_API_KEY"], SECRET)
        self.assertFalse([k for k in rec["env"] if k.startswith("ONEKEY_CWAI")])

    def test_custom_endpoint_and_label(self):
        proc, rec = self.run_runner(ONEKEY_CWAI_PROVIDER="custom", ONEKEY_CWAI_MODEL="qwen", ONEKEY_CWAI_KEY="none", ONEKEY_CWAI_START="editor",
                                    ONEKEY_CWAI_ENDPOINT="http://localhost:11434/v1/chat/completions", ONEKEY_CWAI_LABEL="ollama (via onekey)")
        s = rec["session"]
        self.assertEqual((s["provider_key"], s["provider"]["endpoint"], s["provider"]["name"]), ("custom", "http://localhost:11434/v1/chat/completions", "ollama (via onekey)"))
        self.assertEqual(rec["providers"]["custom"]["endpoint"], "http://localhost:11434/v1/chat/completions")
        self.assertEqual(rec["mode"], "editor")

    def test_menu_start_and_no_provider_leave_the_script_alone(self):
        proc, rec = self.run_runner(ONEKEY_CWAI_START="menu")
        self.assertEqual(rec["mode"], "menu-chosen-by-user")
        self.assertEqual(rec["session"]["provider_key"], "asked-the-user")
        self.assertEqual([c[0] for c in rec["calls"]], ["original_chooser", "original_ensure"])
        proc, rec = self.run_runner(ONEKEY_CWAI_PROVIDER="anthropic", ONEKEY_CWAI_KEY="k", ONEKEY_CWAI_START="menu")
        self.assertEqual(rec["mode"], "menu-chosen-by-user")                         # asked for the menu: the user still chooses
        self.assertEqual(rec["session"]["api_key"], "k")                             # ...but the key is already in

    def test_an_unexpected_script_or_provider_fails_clearly(self):
        bad = Path(self.tmp.name) / "other.py"
        bad.write_text("def main():\n    pass\n")
        proc, _ = self.run_runner(bad, ONEKEY_CWAI_START="chat")
        self.assertEqual(proc.returncode, 3)
        self.assertIn("missing:", proc.stderr)
        proc, _ = self.run_runner(ONEKEY_CWAI_PROVIDER="no-such", ONEKEY_CWAI_KEY="k", ONEKEY_CWAI_START="chat")
        self.assertEqual(proc.returncode, 3)
        self.assertIn("no provider 'no-such'", proc.stderr)
        self.assertEqual(subprocess.run([sys.executable, str(RUNNER)], capture_output=True).returncode, 2)


class RealScriptTests(unittest.TestCase):
    """Runs the user's actual bundled code_with_ai.py through the runner (only missing third-party libraries are stand-ins)."""

    def smoke(self, *args):
        proc = subprocess.run([sys.executable, str(HERE / "real_tui_smoke.py"), *args], capture_output=True, text=True, timeout=60)
        line = next((l for l in proc.stdout.splitlines() if l.startswith("RESULT ")), None)
        self.assertIsNotNone(line, proc.stdout[-500:] + proc.stderr[-800:])
        return json.loads(line[7:])

    def test_native_provider(self):
        r = self.smoke("anthropic", "claude-sonnet-4-6")
        self.assertEqual((r["rc"], r["mode"], r["provider_key"], r["model"], r["has_key"]), (0, "chat", "anthropic", "claude-sonnet-4-6", True))
        self.assertEqual((r["name"], r["type"], r["endpoint"]), ("Anthropic Claude", "anthropic", "https://api.anthropic.com/v1/messages"))
        self.assertEqual(r["leftover_onekey_env"], [])                      # the secret was removed from the environment
        self.assertTrue(r["key_in_provider_env"])
        self.assertGreaterEqual(r["n_providers"], 17)

    def test_gemini_mapping_exists_in_the_real_table(self):
        self.assertEqual(self.smoke("gemini", "gemini-2.5-pro")["provider_key"], "gemini")

    def test_local_model_through_the_custom_provider(self):
        r = self.smoke("custom", "qwen2.5-coder:7b", "http://localhost:11434/v1/chat/completions", "ollama (via onekey)")
        self.assertEqual((r["provider_key"], r["name"], r["type"], r["endpoint"]),
                         ("custom", "ollama (via onekey)", "openai", "http://localhost:11434/v1/chat/completions"))

    def test_every_provider_onekey_maps_to_exists_in_the_real_file(self):
        for key in sorted(set(cwai.PROVIDER_MAP.values())):
            self.assertEqual(self.smoke(key, "m")["provider_key"], key, key)


class TuiCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.proj = self.root / "proj"
        self.proj.mkdir()
        self.out = self.root / "stub.json"
        self.env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.root / "home"), "ONEKEY_CONFIG": str(self.root / "cfg" / "config.json"),
                    "ONEKEY_DATA": str(self.root / "data"), "TERM": "dumb", "NO_COLOR": "1", "FAKE_CWAI_OUT": str(self.out)}

    def tui(self, *argv, **extra):
        env = dict(self.env)
        for k, v in extra.items():
            env.pop(k, None) if v is None else env.__setitem__(k, v)
        return run_cli(["tui", "--script", str(STUB), "-d", str(self.proj), *argv], env)

    def record(self):
        return json.loads(self.out.read_text())

    def test_the_one_key_opens_the_tui_connected(self):
        rc, out, err = self.tui(ONEKEY_API_KEY=SECRET)
        self.assertEqual(rc, 0, out + err)
        rec = self.record()
        self.assertEqual((rec["session"]["provider_key"], rec["session"]["api_key"], rec["mode"]), ("anthropic", SECRET, "chat"))
        self.assertEqual(os.path.realpath(rec["cwd"]), os.path.realpath(self.proj))
        self.assertNotIn("SUPERSECRETKEYVALUE", out + err)
        for needle in ("Code With AI", "anthropic", "claude-sonnet-4-6"):
            self.assertIn(needle, out)
        self.assertFalse([k for k in rec["env"] if k.startswith("ONEKEY")])

    def test_start_screens(self):
        for flag, expected in (("chat", "chat"), ("editor", "editor"), ("ai-only", "ai_only")):
            self.tui("--start", flag, ONEKEY_API_KEY=SECRET)
            self.assertEqual(self.record()["mode"], expected)
            self.out.unlink()
        self.tui("--start", "menu", ONEKEY_API_KEY=SECRET)
        self.assertEqual(self.record()["mode"], "menu-chosen-by-user")

    def test_a_local_model_needs_no_key(self):
        with MockAPI(models={"data": [{"id": "llama3.1:8b"}, {"id": "qwen2.5-coder:7b"}]}) as api:
            rc, out, err = self.tui("--provider", "ollama", "--base-url", api.url + "/v1")
        self.assertEqual(rc, 0, out + err)
        s = self.record()["session"]
        self.assertEqual((s["provider_key"], s["model"], s["api_key"]), ("custom", "qwen2.5-coder:7b", "none"))
        self.assertEqual(s["provider"]["endpoint"], api.url + "/v1/chat/completions")
        self.assertIn("using local model qwen2.5-coder:7b", out)

    def test_without_any_key_the_tui_asks_for_itself(self):
        rc, out, err = self.tui()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("no key is configured", out + err)
        self.assertEqual(self.record()["session"]["provider_key"], "asked-the-user")

    def test_the_saved_setup_from_onekey_setup_is_used(self):
        run_cli(["setup", "--key", "gsk_abcdefghijklmnop"], self.env)
        rc, out, _ = self.tui()
        self.assertEqual((self.record()["session"]["provider_key"], self.record()["session"]["api_key"]), ("groq", "gsk_abcdefghijklmnop"))

    def test_dry_run_starts_nothing_and_hides_the_key(self):
        rc, out, _ = self.tui("--dry-run", ONEKEY_API_KEY=SECRET)
        self.assertEqual(rc, 0)
        self.assertFalse(self.out.exists())
        self.assertIn("passed through the environment", out)
        self.assertNotIn("SUPERSECRETKEYVALUE", out)

    def test_missing_script_and_unsafe_endpoint(self):
        rc, _, err = run_cli(["tui", "--script", "/no/such.py", "-d", str(self.proj)], dict(self.env, ONEKEY_API_KEY=SECRET))
        self.assertEqual(rc, 2)
        self.assertIn("was not found", err)
        rc, _, err = self.tui("--provider", "mistral", "--base-url", "http://api.example.com/v1", "--model", "m", ONEKEY_API_KEY="mistral-key-12345")
        self.assertEqual(rc, 2)
        self.assertIn("plain http", err)

    def test_the_bundled_script_asks_before_installing_anything(self):
        env = dict(self.env, ONEKEY_API_KEY=SECRET)
        with mock.patch.object(cwai, "missing_deps", return_value=["prompt_toolkit"]):
            rc, out, err = run_cli(["tui", "-d", str(self.proj)], env)
        self.assertEqual(rc, 2)
        self.assertIn("python -m pip install prompt_toolkit", err)
        with mock.patch.object(cwai, "missing_deps", return_value=["prompt_toolkit"]), mock.patch.object(cwai, "launch", return_value=0) as launch, \
                mock.patch.object(cwai, "ensure_deps") as ensure:
            rc, out, err = run_cli(["tui", "--install-deps", "-d", str(self.proj)], env)
        self.assertEqual(rc, 0, out + err)
        self.assertTrue(ensure.call_args.kwargs["auto"])
        self.assertTrue(launch.called)
        cmd = launch.call_args.args[0]
        self.assertEqual(Path(cmd[2]), cwai.VENDORED)                                # the bundled script was what would run

    def test_a_custom_script_manages_its_own_requirements(self):
        with mock.patch.object(cwai, "missing_deps", return_value=["prompt_toolkit"]):
            rc, out, err = self.tui(ONEKEY_API_KEY=SECRET)
        self.assertEqual(rc, 0, out + err)

    def test_the_onekey_shell_can_open_it(self):
        env = dict(self.env, ONEKEY_API_KEY=SECRET, ONEKEY_CWAI=str(STUB), ONEKEY_BASE_URL="http://127.0.0.1:1")
        rc, out, err = run_cli(["shell", "-d", str(self.proj)], env, inputs=["/tui editor", "/exit"])
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.record()["mode"], "editor")
        self.assertEqual(self.record()["session"]["api_key"], SECRET)

    def test_harness_list_mentions_the_tui(self):
        rc, out, _ = run_cli(["harness", "list"], dict(self.env, ONEKEY_API_KEY=SECRET))
        self.assertIn("Code With AI terminal UI (bundled)", out)
        self.assertIn("onekey tui", out)


if __name__ == "__main__":
    unittest.main()
