import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from onekey import engine, goose_harness as g, harness, providers
from onekey.providers import resolve

from mock_api import MockAPI, anthropic_text, anthropic_tool, openai_text

HERE = Path(__file__).parent
SRC = str(HERE.parent / "src")
SECRET = "sk-ant-SUPERSECRETKEYVALUE123456"
GIT = ["-c", "user.name=t", "-c", "user.email=t@t"]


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


def write_exe(path: Path, source_file: Path, header=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text((f"#!{sys.executable}\n" if header else "") + source_file.read_text())
    path.chmod(0o755)
    return path


def make_repo(path: Path, files=None):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    for name, text in (files or {"README.md": "# demo\n"}).items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    subprocess.run(["git", "-C", str(path), *GIT, "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), *GIT, "commit", "-q", "-m", "init"], check=True)
    return path


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.bin = self.root / "bin"
        write_exe(self.bin / "goose", HERE / "fake_goose.py")
        self.rec = self.root / "calls"
        self.base_path = os.environ.get("PATH", "")
        self.env = {"PATH": str(self.bin) + os.pathsep + self.base_path, "HOME": str(self.root / "home"),
                    "ONEKEY_CONFIG": str(self.root / "cfg" / "config.json"), "ONEKEY_DATA": str(self.root / "data"),
                    "TERM": "dumb", "NO_COLOR": "1", "PYTHONPATH": SRC, "FAKE_AGENT_DIR": str(self.rec),
                    "FAKE_GOOSE_SRC": str(HERE / "fake_goose.py")}
        os.environ["FAKE_GOOSE_SRC"] = self.env["FAKE_GOOSE_SRC"]
        self.addCleanup(lambda: os.environ.pop("FAKE_GOOSE_SRC", None))
        self.proj = make_repo(self.root / "proj")

    def cli(self, *argv, **extra):
        env = dict(self.env)
        for k, v in extra.items():
            env.pop(k, None) if v is None else env.__setitem__(k, v)
        return run_cli(list(argv), env)

    def calls(self):
        return [json.loads(p.read_text()) for p in sorted(self.rec.glob("goose-*.json"))] if self.rec.exists() else []

    def write_config(self, **cfg):
        path = self.root / "cfg" / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cfg))


class UnitTests(unittest.TestCase):
    def test_provider_mapping_is_limited_to_verified_providers(self):
        for onekey_name, goose_id in g.PROVIDER_MAP.items():
            self.assertIn(onekey_name, providers.PROVIDERS)
        c = resolve({}, env={"ONEKEY_API_KEY": "sk-ant-abcdefghij"})
        self.assertEqual(g.provider_for(c), ("anthropic", {}))
        with self.assertRaises(engine.EngineError) as ctx:
            g.provider_for(resolve({}, env={"GROQ_API_KEY": "gsk_abcdefghij"}))
        self.assertIn("groq", str(ctx.exception))
        self.assertIn("goose configure", str(ctx.exception))

    def test_ollama_host_is_derived_from_the_endpoint(self):
        c = resolve({}, env={}, provider_override="ollama", model_override="qwen2.5-coder:7b", base_url_override="http://box:11434/v1")
        self.assertEqual(g.provider_for(c), ("ollama", {"OLLAMA_HOST": "http://box:11434"}))

    def test_command_and_environment(self):
        c = resolve({}, env={"ONEKEY_API_KEY": "sk-ant-abcdefghij"})
        cmd = g.build_command("goose", "do it", c, builtins=("developer", "memory"), max_turns=12)
        self.assertEqual(cmd, ["goose", "run", "--no-session", "--provider", "anthropic", "--model", "claude-sonnet-4-6",
                               "--with-builtin", "developer,memory", "--max-turns", "12", "-t", "do it"])
        self.assertEqual(g.build_command("goose", "p", None), ["goose", "run", "--no-session", "--with-builtin", "developer", "-t", "p"])
        env = g.build_env(c, "auto")
        self.assertEqual(env["GOOSE_DISABLE_KEYRING"], "1")                    # unattended runs must never wait on a keychain
        self.assertEqual((env["GOOSE_PROVIDER"], env["GOOSE_MODEL"], env["GOOSE_MODE"]), ("anthropic", "claude-sonnet-4-6", "auto"))
        self.assertNotIn("sk-ant", json.dumps(env))                            # the key itself is added separately, under its own variable
        self.assertEqual(set(g.build_env(None)), {"GOOSE_DISABLE_KEYRING", "GOOSE_MODE"})

    def test_tool_servers_registration(self):
        cfg = {"mcp": {"mine": {"command": ["x"]}}}
        added = g.enable_tools(cfg, "/opt/goose", ["computercontroller", "memory"])
        self.assertEqual(added, ["goose-computercontroller", "goose-memory"])
        self.assertEqual(cfg["mcp"]["goose-memory"], {"command": ["/opt/goose", "mcp", "memory"]})
        self.assertIn("mine", cfg["mcp"])
        self.assertEqual(g.enabled_tools(cfg), ["computercontroller", "memory"])
        with self.assertRaises(engine.EngineError):
            g.enable_tools(cfg, "/opt/goose", ["developer"])                   # not served by `goose mcp`: it is in-process
        self.assertEqual(g.disable_tools(cfg, ["memory", "tutorial"]), ["goose-memory"])
        self.assertEqual(g.enabled_tools(cfg), ["computercontroller"])

    def test_bundled_names_match_goose_source(self):
        self.assertEqual(set(g.BUNDLED_MCP), {"computercontroller", "autovisualiser", "memory", "tutorial"})

    def test_find_goose_precedence(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            fake = write_exe(d / "bin" / "goose", HERE / "fake_goose.py")
            built = write_exe(d / "vendor" / "target" / "release" / "goose", HERE / "fake_goose.py")
            with mock.patch.dict(os.environ, {"PATH": "/nonexistent", "ONEKEY_GOOSE_DIR": str(d / "vendor"), "ONEKEY_DATA": str(d / "data")}, clear=True):
                self.assertEqual(g.find_goose(), str(built))
            with mock.patch.dict(os.environ, {"PATH": str(d / "bin"), "ONEKEY_GOOSE_DIR": str(d / "vendor")}, clear=True):
                self.assertEqual(g.find_goose(), str(fake))
            with mock.patch.dict(os.environ, {"PATH": str(d / "bin"), "ONEKEY_GOOSE_BIN": str(built)}, clear=True):
                self.assertEqual(g.find_goose(), str(built))
            with mock.patch.dict(os.environ, {"PATH": "/nonexistent", "ONEKEY_GOOSE_DIR": str(d / "none"), "ONEKEY_DATA": str(d / "data")}, clear=True):
                self.assertIsNone(g.find_goose())
            self.assertEqual(g.get_version(str(fake)), "1.99.0")
            self.assertEqual(g.get_version("/nonexistent/goose"), "")


class InstallTests(Base):
    def setUp(self):
        super().setUp()
        self.upstream = make_repo(self.root / "upstream", {"crates/goose-cli/Cargo.toml": "[package]\nname='goose-cli'\n", "README.md": "v1\n"})
        self.repo_url = f"file://{self.upstream}"
        self.dest = self.root / "vendor" / "goose"
        write_exe(self.bin / "cargo", HERE / "fake_cargo.py")

    def say(self):
        lines = []
        return lines, lines.append

    def test_clone_then_update(self):
        lines, say = self.say()
        g.install(self.dest, repo=self.repo_url, say=say)
        self.assertTrue((self.dest / "crates" / "goose-cli" / "Cargo.toml").exists())
        self.assertIn("cloning", lines[0])
        (self.upstream / "README.md").write_text("v2\n")
        subprocess.run(["git", "-C", str(self.upstream), *GIT, "commit", "-qam", "update"], check=True)
        g.install(self.dest, repo=self.repo_url, say=say)
        self.assertIn("updating", lines[-1])
        self.assertEqual((self.dest / "README.md").read_text(), "v2\n")

    def test_build_produces_a_usable_binary(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.bin) + os.pathsep + self.base_path, "ONEKEY_GOOSE_DIR": str(self.dest), "ONEKEY_DATA": str(self.root / "d")}):
            g.install(self.dest, build=True, repo=self.repo_url, cargo_args=["--features", "x"], say=lambda m: None)
        exe = self.dest / "target" / "release" / "goose"
        self.assertTrue(exe.exists())
        args = json.loads((self.dest / "cargo-args.json").read_text())
        self.assertEqual(args[:4], ["build", "--release", "-p", "goose-cli"])
        self.assertEqual(args[4:], ["--features", "x"])

    def test_errors_are_explained(self):
        with self.assertRaises(engine.EngineError) as ctx:
            g.install(self.root / "x", repo=f"file://{self.root}/missing-repo", say=lambda m: None)
        self.assertIn("git failed", str(ctx.exception))
        with mock.patch.dict(os.environ, {"PATH": str(self.root / "emptybin") + os.pathsep + shutil.which("git").rsplit("/", 1)[0]}):
            with self.assertRaises(engine.EngineError) as ctx:
                g.install(self.dest, build=True, repo=self.repo_url, say=lambda m: None)
        self.assertIn("rustup", str(ctx.exception))
        self.assertIn("download_cli.sh", str(ctx.exception))
        with mock.patch.dict(os.environ, {"PATH": str(self.bin) + os.pathsep + self.base_path, "FAKE_CARGO_FAIL": "1"}):
            with self.assertRaises(engine.EngineError) as ctx:
                g.install(self.root / "again", build=True, repo=self.repo_url, say=lambda m: None)
        self.assertIn("cargo build failed", str(ctx.exception))


class GooseCliTests(Base):
    def test_install_without_flags_only_explains(self):
        rc, out, _ = self.cli("goose", "install")
        self.assertEqual(rc, 0)
        self.assertIn("download_cli.sh | bash", out)
        self.assertIn("never runs the curl installer", out)
        self.assertFalse((self.root / "data" / "vendor").exists())

    def test_clone_through_the_cli_and_dry_run(self):
        upstream = make_repo(self.root / "up", {"a.txt": "x"})
        rc, out, _ = self.cli("goose", "install", "--clone", "--dry-run", ONEKEY_GOOSE_REPO=f"file://{upstream}")
        self.assertIn("would clone", out)
        self.assertFalse((self.root / "data" / "vendor").exists())
        rc, out, err = self.cli("goose", "install", "--clone", "--into", str(self.root / "gooseclone"), ONEKEY_GOOSE_REPO=f"file://{upstream}")
        self.assertEqual(rc, 0, out + err)
        self.assertTrue((self.root / "gooseclone" / "a.txt").exists())
        rc, out, err = self.cli("goose", "install", "--clone", "--into", str(self.root / "bad"), ONEKEY_GOOSE_REPO="file:///nope")
        self.assertEqual(rc, 1)
        self.assertIn("git failed", err)

    def test_status(self):
        rc, out, _ = self.cli("goose", "status", ONEKEY_API_KEY=SECRET)
        self.assertIn("found", out)
        self.assertIn("1.99.0", out)
        self.assertIn("anthropic -> goose provider 'anthropic'", out)
        self.assertIn("none enabled", out)
        rc, out, _ = self.cli("goose", "status", ONEKEY_API_KEY="gsk_abcdefghijk")
        self.assertIn("cannot be configured from a 'groq' key", out)
        rc, out, _ = self.cli("goose", "status", PATH=self.base_path)
        self.assertIn("not installed", out)
        self.assertIn("none configured", out)

    def test_tools_enable_all_and_remove(self):
        rc, out, _ = self.cli("goose", "tools")
        self.assertEqual(rc, 0)
        self.assertIn("goose-computercontroller", out)
        cfg = json.loads((self.root / "cfg" / "config.json").read_text())
        self.assertEqual(cfg["mcp"]["goose-computercontroller"]["command"][1:], ["mcp", "computercontroller"])
        self.assertTrue(os.path.isabs(cfg["mcp"]["goose-computercontroller"]["command"][0]))
        self.cli("goose", "tools", "--all")
        self.assertEqual(len(json.loads((self.root / "cfg" / "config.json").read_text())["mcp"]), 4)
        rc, out, _ = self.cli("goose", "tools", "--remove", "memory", "tutorial")
        self.assertIn("goose-memory", out)
        rc, out, _ = self.cli("goose", "status")
        self.assertIn("autovisualiser, computercontroller", out)
        rc, _, err = self.cli("goose", "tools", "developer")
        self.assertEqual(rc, 2)
        self.assertIn("unknown goose tool", err)
        rc, _, err = self.cli("goose", "tools", PATH=self.base_path)
        self.assertEqual(rc, 1)
        self.assertIn("not installed", err)

    def test_goose_tools_work_inside_onekeys_own_agent(self):
        self.cli("goose", "tools")
        script = [anthropic_tool("mcp__goose-computercontroller__web_scrape", {"url": "https://example.org"}, id="m"), anthropic_text("scraped it")]
        with MockAPI(script) as api:
            rc, out, err = self.cli("run", "-d", str(self.proj), "--learn", "off", "read that page", ONEKEY_API_KEY=SECRET, ONEKEY_BASE_URL=api.url)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("mcp__goose-computercontroller__web_scrape", {t["name"] for t in api.requests[0][2]["tools"]})
        self.assertEqual(api.requests[1][2]["messages"][-1]["content"][0]["content"], "scraped https://example.org via goose computercontroller")

    def test_goose_tools_obey_read_only_and_permission_rules(self):
        self.cli("goose", "tools")
        script = [anthropic_text("planned")]
        with MockAPI(script) as api:
            self.cli("run", "-d", str(self.proj), "--agent", "plan", "--learn", "off", "look", ONEKEY_API_KEY=SECRET, ONEKEY_BASE_URL=api.url)
        self.assertFalse(any(t["name"].startswith("mcp__goose") for t in api.requests[0][2]["tools"]))   # the plan agent never sees external tools
        script = [anthropic_tool("mcp__goose-computercontroller__web_scrape", {"url": "u"}, id="m"), anthropic_text("declined")]
        with MockAPI(script) as api:
            rc, out, _ = run_cli(["run", "-d", str(self.proj), "--mode", "ask", "--learn", "off", "scrape"],
                                 dict(self.env, ONEKEY_API_KEY=SECRET, ONEKEY_BASE_URL=api.url), inputs=["n"])
        self.assertTrue(api.requests[1][2]["messages"][-1]["content"][0]["is_error"])


class GooseBackendTests(Base):
    def test_run_uses_the_one_key_and_hands_goose_everything_it_needs(self):
        self.cli("memory", "add", "Prefers short answers")
        rc, out, err = self.cli("run", "--backend", "goose", "-d", str(self.proj), "--learn", "off", "add the feature", ONEKEY_API_KEY=SECRET)
        self.assertEqual(rc, 0, out + err)
        call = self.calls()[0]
        a = call["argv"]
        self.assertEqual(a[:8], ["run", "--no-session", "--provider", "anthropic", "--model", "claude-sonnet-4-6", "--with-builtin", "developer"])
        self.assertEqual(a[-2], "-t")
        self.assertIn("Prefers short answers", a[-1])
        self.assertTrue(a[-1].endswith("add the feature"))
        self.assertEqual(call["env"]["ANTHROPIC_API_KEY"], SECRET)              # the one key, under the variable goose reads
        self.assertEqual((call["env"]["GOOSE_PROVIDER"], call["env"]["GOOSE_MODE"], call["env"]["GOOSE_DISABLE_KEYRING"]), ("anthropic", "auto", "1"))
        self.assertNotIn(SECRET, " ".join(a))
        for needle in ("goose backend", "goose: starting", "finished", "built_by_goose.txt"):
            self.assertIn(needle, out)
        self.assertNotIn("SUPERSECRETKEYVALUE", out + err)

    def test_works_without_a_key_using_gooses_own_configuration(self):
        rc, out, err = self.cli("run", "--backend", "goose", "-d", str(self.proj), "do it")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("--provider", self.calls()[0]["argv"])
        self.assertNotIn("GOOSE_PROVIDER", self.calls()[0]["env"])

    def test_a_provider_goose_cannot_be_configured_for_is_a_clear_error(self):
        rc, _, err = self.cli("run", "--backend", "goose", "-d", str(self.proj), "x", ONEKEY_API_KEY="gsk_abcdefghijk", ONEKEY_PROVIDER="groq")
        self.assertEqual(rc, 2)
        self.assertIn("'groq'", err)
        self.assertEqual(self.calls(), [])

    def test_ask_mode_is_refused_rather_than_silently_ignored(self):
        rc, _, err = self.cli("run", "--backend", "goose", "--mode", "ask", "-d", str(self.proj), "x")
        self.assertEqual(rc, 2)
        self.assertIn("ask mode", err)

    def test_readonly_is_by_instruction_and_a_violation_is_reported(self):
        rc, out, _ = self.cli("run", "--backend", "goose", "--mode", "readonly", "-d", str(self.proj), "look around")
        self.assertIn("read-only task", self.calls()[0]["argv"][-1])
        self.assertFalse((self.proj / "built_by_goose.txt").exists())
        # a goose that ignores the request is called out
        self.cli("run", "--backend", "goose", "-d", str(self.proj), "--learn", "off", "do work")
        shutil.rmtree(self.rec)
        (self.proj / "built_by_goose.txt").unlink()
        script = self.bin / "goose"
        script.write_text(script.read_text().replace('if "read-only task" not in blob:', "if True:"))
        rc, out, _ = self.cli("run", "--backend", "goose", "--mode", "readonly", "-d", str(self.proj), "look around")
        self.assertIn("goose was asked to stay read-only but changed: built_by_goose.txt", out)

    def test_builtins_and_turn_limit_are_configurable(self):
        self.write_config(goose_builtins=["developer", "memory"])
        self.cli("run", "--backend", "goose", "-d", str(self.proj), "--learn", "off", "--max-turns", "7", "x")
        a = self.calls()[0]["argv"]
        self.assertEqual(a[a.index("--with-builtin") + 1], "developer,memory")
        self.assertEqual(a[a.index("--max-turns") + 1], "7")

    def test_failure_is_reported_and_recorded(self):
        rc, out, _ = self.cli("run", "--backend", "goose", "-d", str(self.proj), "x", FAKE_AGENT_FAIL="goose")
        self.assertEqual(rc, 1)
        self.assertIn("goose exited with code 1", out)

    def test_a_local_model_is_found_from_its_server(self):
        env = {"ONEKEY_API_KEY": None}
        with MockAPI(models={"data": [{"id": "llama3.1:8b"}, {"id": "qwen2.5-coder:7b"}]}) as api:
            rc, out, err = self.cli("run", "--backend", "goose", "--provider", "ollama", "--base-url", api.url + "/v1", "-d", str(self.proj), "--learn", "off", "x", **env)
        self.assertEqual(rc, 0, out + err)
        call = self.calls()[0]
        self.assertEqual(call["argv"][call["argv"].index("--model") + 1], "qwen2.5-coder:7b")
        self.assertEqual(call["env"]["GOOSE_PROVIDER"], "ollama")
        self.assertEqual(call["env"]["OLLAMA_HOST"], api.url)

    def test_not_installed_gives_the_install_options(self):
        rc, _, err = self.cli("run", "--backend", "goose", "-d", str(self.proj), "x", PATH=self.base_path)
        self.assertEqual(rc, 2)
        self.assertIn("onekey harness install goose", err)
        self.assertIn("onekey goose install --clone --build", err)

    def test_dry_run_masks_the_key_and_memory(self):
        self.cli("memory", "add", "a private preference")
        rc, out, _ = self.cli("run", "--backend", "goose", "-d", str(self.proj), "--dry-run", "x", ONEKEY_API_KEY=SECRET)
        self.assertEqual(rc, 0)
        self.assertIn("--with-builtin developer", out)
        self.assertIn("chars of memory context", out)
        self.assertNotIn("private preference", out)
        self.assertNotIn("SUPERSECRETKEYVALUE", out)
        self.assertEqual(self.calls(), [])


class GooseInTheHarnessTests(Base):
    def test_goose_is_listed_installable_and_routable(self):
        rc, out, _ = self.cli("harness", "list")
        self.assertIn("goose", out)
        self.assertIn("1.99.0", out)
        self.assertIn("goose-mcp", out)
        rc, out, _ = self.cli("harness", "install", "goose", PATH=self.base_path)
        self.assertIn("download_cli.sh", out)
        self.assertIn("onekey goose install --clone", out)
        info = {i.name: i for i in harness.status({}, (False, "x"))}
        self.assertIn("goose", info)
        infos = [harness.BackendInfo(n, "cli", True, "", "") for n in ("builtin", "claude", "opencode", "goose", "hermes")]
        self.assertEqual(harness.route("add a button", "feature", "simple", {}, infos), ["builtin", "claude", "opencode", "goose", "hermes"])
        self.assertEqual(harness.route("big", "refactor", "complex", {}, infos), ["claude", "opencode", "goose", "hermes", "builtin"])

    def test_auto_routing_and_fallback_can_land_on_goose(self):
        rc, out, err = self.cli("run", "--backend", "opencode,goose", "-d", str(self.proj), "--learn", "off", "do it")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("opencode could not run", out)
        self.assertEqual(len(self.calls()), 1)
        shutil.rmtree(self.rec)
        rc, out, _ = self.cli("run", "--backend", "auto", "-d", str(self.proj), "--learn", "off", "do it")
        self.assertIn("auto-routing: goose", out)

    def test_goose_runs_in_background_jobs_and_in_worktrees(self):
        rc, out, _ = self.cli("bg", "--backend", "goose", "--worktree", "-d", str(self.proj), "--learn", "off", "--no-notify", "background goose", ONEKEY_API_KEY=SECRET)
        jid = re.search(r"started background job (\w{6})", out).group(1)
        rc, out, _ = self.cli("wait", jid, "--timeout", "40")
        self.assertEqual(rc, 0, out)
        self.assertFalse((self.proj / "built_by_goose.txt").exists())
        call = self.calls()[0]
        self.assertEqual(call["env"]["ANTHROPIC_API_KEY"], SECRET)
        self.assertIn("worktrees", call["cwd"])
        self.assertEqual(self.cli("merge", jid)[0], 0)
        self.assertTrue((self.proj / "built_by_goose.txt").exists())

    def test_compare_goose_against_another_agent(self):
        write_exe(self.bin / "opencode", HERE / "fake_agent.py")
        rc, out, err = self.cli("harness", "compare", "add it", "--backends", "goose,opencode", "-d", str(self.proj), "--learn", "off", ONEKEY_API_KEY=SECRET)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("racing 2 agent(s)", out)
        self.assertIn("goose", out)


if __name__ == "__main__":
    unittest.main()
