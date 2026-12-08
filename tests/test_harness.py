import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from onekey import engine, harness, jobs, memory
from onekey.providers import Credentials

from mock_api import MockAPI, anthropic_sse, anthropic_text
from test_claude import make_fake_claude

HERE = Path(__file__).parent
SRC = str(HERE.parent / "src")
GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@t"]
SECRET = "sk-ant-SUPERSECRETKEYVALUE123456"


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *GIT_ID, *args], capture_output=True, text=True, check=True).stdout.strip()


def make_repo(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / "README.md").write_text("# demo\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "init")
    return path


def install_fake_agents(bindir: Path, names=("opencode", "hermes", "aider")):
    bindir.mkdir(parents=True, exist_ok=True)
    for n in names:
        exe = bindir / n
        exe.write_text(f"#!{sys.executable}\n" + (HERE / "fake_agent.py").read_text())
        exe.chmod(0o755)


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


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.bin = self.root / "bin"
        install_fake_agents(self.bin)
        make_fake_claude(self.bin)
        self.rec = self.root / "calls"
        self.base_path = os.environ.get("PATH", "")
        self.env = {"PATH": str(self.bin) + os.pathsep + self.base_path, "HOME": str(self.root / "home"),
                    "ONEKEY_CONFIG": str(self.root / "cfg" / "config.json"), "ONEKEY_DATA": str(self.root / "data"),
                    "TERM": "dumb", "NO_COLOR": "1", "PYTHONPATH": SRC, "FAKE_AGENT_DIR": str(self.rec)}
        self.proj = make_repo(self.root / "proj")
        self.store = jobs.JobStore(self.root / "data" / "jobs")

    def cli(self, *argv, **extra):
        env = dict(self.env)
        env.update({k: v for k, v in extra.items() if v is not None})
        for k, v in extra.items():
            if v is None:
                env.pop(k, None)
        return run_cli(list(argv), env)

    def calls(self, name):
        return [json.loads(p.read_text()) for p in sorted(self.rec.glob(f"{name}-*.json"))] if self.rec.exists() else []

    def write_config(self, **cfg):
        path = self.root / "cfg" / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cfg))


class RegistryUnitTests(unittest.TestCase):
    CFG = {"backends": {"aider": {"command": ["python3", "--message", "{prompt}"], "description": "aider"},
                        "bad": {"command": []}, "claude": {"command": ["x"]}, "auto": {"command": ["x"]}}}

    def test_names_and_validation(self):
        self.assertEqual(harness.all_names(self.CFG), ["builtin", "claude", "opencode", "goose", "hermes", "engine", "aider"])
        self.assertEqual(harness.parse_backend_arg(None, self.CFG), ["builtin"])
        self.assertEqual(harness.parse_backend_arg("claude, aider,builtin", self.CFG), ["claude", "aider", "builtin"])
        self.assertEqual(harness.parse_backend_arg("auto", self.CFG), ["auto"])
        with self.assertRaises(harness.HarnessError) as ctx:
            harness.parse_backend_arg("nope", self.CFG)
        self.assertIn("Known:", str(ctx.exception))
        with self.assertRaises(harness.HarnessError):
            harness.parse_backend_arg("auto,claude", self.CFG)

    def test_custom_command_templates(self):
        spec = {"command": ["python3", "--ask", "{prompt}", "--cwd", "{cwd}"], "model_args": ["--model", "{model}"]}
        cmd = harness.build_custom_command("x", spec, "do it", "anthropic", "m1", "/w")
        self.assertEqual(cmd[1:], ["--ask", "do it", "--cwd", "/w", "--model", "m1"])
        appended = harness.build_custom_command("x", {"command": ["python3", "-q"]}, "do it")
        self.assertEqual(appended[1:], ["-q", "do it"])
        with self.assertRaises(engine.EngineError):
            harness.build_custom_command("x", {"command": ["definitely-not-installed-xyz"]}, "p")

    def test_routing(self):
        def info(name, ok=True):
            return harness.BackendInfo(name, "cli", ok, "", "")
        infos = [info("builtin"), info("claude"), info("opencode"), info("hermes", False), info("aider")]
        self.assertEqual(harness.route("add a button", "feature", "simple", {}, infos), ["builtin", "claude", "opencode", "aider"])
        self.assertEqual(harness.route("rewrite everything", "refactor", "complex", {}, infos), ["claude", "opencode", "builtin", "aider"])
        cfg = {"routing": [{"match": "review", "backend": "opencode"}, {"match": "docs|readme", "backend": "aider"},
                           {"match": "x", "backend": "hermes"}, {"match": "(", "backend": "claude"}, "junk"]}
        self.assertEqual(harness.route("write the README", "docs", "simple", cfg, infos)[0], "aider")
        self.assertEqual(harness.route("review the code", "review", "simple", cfg, infos)[0], "opencode")
        self.assertNotIn("hermes", harness.route("x", "general", "simple", cfg, infos))          # unavailable target ignored
        with self.assertRaises(harness.HarnessError):
            harness.route("t", "general", "simple", {}, [info("builtin", False)])

    def test_pipeline_defaults_prefer_a_different_reviewer(self):
        mk = lambda *ok: [harness.BackendInfo(n, "cli", n in ok, "", "") for n in ("builtin", "claude", "opencode", "hermes")]
        self.assertEqual(harness.pipeline_defaults(mk("builtin", "claude", "opencode")), ("claude", "builtin", "claude"))
        self.assertEqual(harness.pipeline_defaults(mk("builtin")), ("builtin", "builtin", "builtin"))
        self.assertEqual(harness.pipeline_defaults(mk("hermes", "opencode")), ("opencode", "opencode", "hermes"))

    def test_verdicts(self):
        self.assertEqual(harness.parse_verdict("ok\nVERDICT: APPROVE\n"), "approve")
        self.assertEqual(harness.parse_verdict("VERDICT: CHANGES NEEDED\n- bug"), "changes")
        self.assertEqual(harness.parse_verdict("I think changes requested here"), "changes")
        self.assertEqual(harness.parse_verdict("no idea"), "unclear")

    def test_context_prefix(self):
        self.assertEqual(harness.context_prefix("", {}), "")
        self.assertIn("likes tabs", harness.context_prefix("About the user:\n- likes tabs", {}))


class GitHelpersTests(Base):
    def test_git_paths(self):
        self.assertEqual(harness.git_paths(self.proj), set())
        (self.proj / "README.md").write_text("changed")
        (self.proj / "new.txt").write_text("n")
        (self.proj / "sub").mkdir()
        (self.proj / "sub" / "deep.txt").write_text("d")
        self.assertEqual(harness.git_paths(self.proj), {"README.md", "new.txt", "sub/deep.txt"})
        plain = self.root / "plain"
        plain.mkdir()
        self.assertEqual(harness.git_paths(plain), set())

    def test_worktree_shares_project_memory_with_its_repo(self):
        store = jobs.JobStore(self.root / "data" / "jobs")
        job = jobs.create_worktree(store, store.create("t", "builtin", str(self.proj), {}))
        main_mem = memory.Memory(self.proj, self.root / "data")
        wt_mem = memory.Memory(job.run_cwd, self.root / "data")
        self.assertEqual(main_mem.path("project"), wt_mem.path("project"))
        main_mem.add("project", "Tests run with make test")
        self.assertEqual(wt_mem.read("project"), ["Tests run with make test"])
        self.assertEqual(memory.canonical_root(self.proj), self.proj.resolve())

    def test_run_capture_streams_and_keeps_a_tail(self):
        seen = []
        rc, tail = engine.run_capture([sys.executable, "-c", "print('a'); print('b'); import sys; print('err', file=sys.stderr); sys.exit(4)"],
                                      os.environ, str(self.root), on_line=seen.append)
        self.assertEqual((rc, seen), (4, ["a", "b", "err"]))
        self.assertEqual(tail, ["a", "b", "err"])
        rc, tail = engine.run_capture([sys.executable, "-c", "for i in range(200): print(i)"], os.environ, str(self.root), keep=5)
        self.assertEqual(tail, ["195", "196", "197", "198", "199"])
        rc, _ = engine.run_capture([sys.executable, "-c", "import time; time.sleep(5)"], os.environ, str(self.root), timeout=0.5)
        self.assertNotEqual(rc, 0)
        with self.assertRaises(engine.EngineError):
            engine.run_capture(["/nonexistent/agent"], os.environ, str(self.root))

    def test_external_command_building_without_a_key_and_with_modes(self):
        creds = Credentials("anthropic", "ANTHROPIC_API_KEY", "k", "m1", "t", "anthropic", "u", 1, ("k",), False)
        self.assertEqual(engine.build_external_command("opencode", "oc", creds, "p"), ["oc", "run", "p", "--model", "anthropic/m1"])
        self.assertEqual(engine.build_external_command("opencode", "oc", None, "p"), ["oc", "run", "p"])
        self.assertEqual(engine.build_external_command("opencode", "oc", creds, "p", readonly=True)[-2:], ["--agent", "plan"])
        self.assertEqual(engine.build_external_command("opencode", "oc", creds, "p", unattended=True)[-1], "--auto")
        self.assertNotIn("--auto", engine.build_external_command("opencode", "oc", creds, "p", unattended=True, readonly=True))
        self.assertEqual(engine.build_external_command("hermes", "h", None, "p"), ["h", "chat", "-q", "p"])
        self.assertEqual(engine.build_env({"A": "1", "ONEKEY_API_KEY": "x"}, None), {"A": "1"})
        self.assertEqual(engine.display(["a", "b c"], None, "m"), "a 'b c'")


class ListAndInstallTests(Base):
    def test_harness_list_reports_availability(self):
        self.write_config(backends={"aider": {"command": ["aider"], "description": "pair programming"}, "ghost": {"command": ["no-such-tool-xyz"]}},
                          routing=[{"match": "review", "backend": "claude"}])
        rc, out, _ = self.cli("harness", "list", ONEKEY_API_KEY=SECRET)
        self.assertEqual(rc, 0)
        for needle in ("builtin", "claude", "opencode", "hermes", "engine", "aider", "ghost", "not installed", "review", "-> claude",
                       "read-only: enforced (plan agent)"):
            self.assertIn(needle, out)
        rc, out, _ = self.cli("harness", "list", PATH=self.base_path)
        self.assertIn("needs a key", out)
        self.assertIn("onekey harness install", out)

    def test_install_prints_hints_and_never_installs(self):
        rc, out, _ = self.cli("harness", "install", PATH=self.base_path)
        for needle in ("npm install -g @anthropic-ai/claude-code", "opencode", "pip install hermes-agent", "docs:", "never runs installers"):
            self.assertIn(needle, out)
        rc, out, _ = self.cli("harness", "install", "opencode")
        self.assertIn("installed:", out)
        rc, out, _ = self.cli("harness", "install", "nonsense")
        self.assertIn("no install hint", out)


class ExternalBackendTests(Base):
    def test_opencode_runs_with_capture_memory_and_change_detection(self):
        self.cli("memory", "add", "Prefers tabs over spaces")
        rc, out, err = self.cli("run", "--backend", "opencode", "-d", str(self.proj), "--learn", "off", "add the feature", ONEKEY_API_KEY=SECRET)
        self.assertEqual(rc, 0, out + err)
        call = self.calls("opencode")[0]
        self.assertEqual(call["argv"][0], "run")
        prompt = call["argv"][1]
        self.assertIn("Prefers tabs over spaces", prompt)                       # onekey memory reached the agent
        self.assertTrue(prompt.rstrip().endswith("add the feature"))
        self.assertEqual(call["argv"][2:4], ["--model", "anthropic/claude-sonnet-4-6"])
        self.assertEqual(call["env"]["ANTHROPIC_API_KEY"], SECRET)
        for needle in ("opencode backend", "opencode: working...", "implemented the task", "finished", "built_by_opencode.txt"):
            self.assertIn(needle, out)
        self.assertTrue((self.proj / "built_by_opencode.txt").exists())
        rc, out, _ = self.cli("search", "add the feature")                       # recorded for recall
        self.assertIn("add the feature", out)

    def test_works_without_any_api_key_using_the_tools_own_login(self):
        rc, out, err = self.cli("run", "--backend", "hermes", "-d", str(self.proj), "do a thing")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.calls("hermes")[0]["argv"], ["chat", "-q", "do a thing"])
        rc, out, _ = self.cli("run", "--backend", "opencode", "-d", str(self.proj), "do a thing")
        self.assertNotIn("--model", self.calls("opencode")[0]["argv"])

    def test_failure_exit_code_and_message(self):
        rc, out, _ = self.cli("run", "--backend", "hermes", "-d", str(self.proj), "x", FAKE_AGENT_FAIL="hermes")
        self.assertEqual(rc, 1)
        self.assertIn("something went wrong", out)
        self.assertIn("hermes exited with code 1", out)

    def test_readonly_is_enforced_where_possible_and_requested_otherwise(self):
        self.cli("run", "--backend", "opencode", "--agent", "plan", "-d", str(self.proj), "look around")
        argv = self.calls("opencode")[0]["argv"]
        self.assertEqual(argv[-2:], ["--agent", "plan"])
        self.cli("run", "--backend", "hermes", "--mode", "readonly", "-d", str(self.proj), "look around")
        self.assertIn("do NOT modify", self.calls("hermes")[0]["argv"][2])
        self.assertFalse((self.proj / "built_by_hermes.txt").exists())

    def test_review_task_suggests_readonly(self):
        rc, out, _ = self.cli("do", "review", "--backend", "opencode", "-d", str(self.proj))
        self.assertEqual(rc, 0)
        self.assertEqual(self.calls("opencode")[0]["argv"][-2:], ["--agent", "plan"])

    def test_learning_loop_runs_after_an_external_agent_changed_files(self):
        reflect = anthropic_text(json.dumps({"memory": [{"scope": "project", "text": "Features land in built_by files"}], "skills": []}))
        with MockAPI([reflect]) as api:
            rc, out, err = self.cli("run", "--backend", "hermes", "-d", str(self.proj), "add the feature", ONEKEY_API_KEY=SECRET, ONEKEY_BASE_URL=api.url)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("learned", out)
        rc, out, _ = self.cli("memory", "-d", str(self.proj))
        self.assertIn("Features land in built_by files", out)
        self.assertEqual(len(api.requests), 1)

    def test_no_learning_when_nothing_changed_or_when_off(self):
        with MockAPI([]) as api:
            self.cli("run", "--backend", "hermes", "-d", str(self.proj), "look", "--agent", "plan", ONEKEY_API_KEY=SECRET, ONEKEY_BASE_URL=api.url)
            self.cli("run", "--backend", "hermes", "-d", str(self.proj), "--learn", "off", "go", ONEKEY_API_KEY=SECRET, ONEKEY_BASE_URL=api.url)
        self.assertEqual(api.requests, [])

    def test_dry_run_hides_memory_and_key(self):
        self.cli("memory", "add", "Secret-ish preference about colours")
        rc, out, _ = self.cli("run", "--backend", "opencode", "-d", str(self.proj), "--dry-run", "x", ONEKEY_API_KEY=SECRET)
        self.assertEqual(rc, 0)
        self.assertIn("chars of memory context", out)
        self.assertNotIn("colours", out)
        self.assertNotIn("SUPERSECRETKEYVALUE", out)
        self.assertEqual(self.calls("opencode"), [])

    def test_missing_agent_is_a_clean_error_with_install_hint(self):
        rc, _, err = self.cli("run", "--backend", "opencode", "-d", str(self.proj), "x", PATH=self.base_path)
        self.assertEqual(rc, 2)
        self.assertIn("not installed", err)
        self.assertIn("onekey harness install opencode", err)


class CustomBackendTests(Base):
    def test_custom_cli_agent_from_the_config(self):
        self.write_config(backends={"aider": {"command": ["aider", "--yes-always", "--message", "{prompt}"], "env": {"EXTRA_FLAG": "on"}}})
        rc, out, err = self.cli("run", "--backend", "aider", "-d", str(self.proj), "--learn", "off", "refactor it", ONEKEY_API_KEY=SECRET)
        self.assertEqual(rc, 0, out + err)
        call = self.calls("aider")[0]
        self.assertEqual(call["argv"][:2], ["--yes-always", "--message"])
        self.assertTrue(call["argv"][2].endswith("refactor it"))
        self.assertEqual(call["env"]["EXTRA_FLAG"], "on")
        self.assertEqual(call["env"]["ANTHROPIC_API_KEY"], SECRET)
        self.assertIn("aider backend", out)
        self.assertTrue((self.proj / "built_by_aider.txt").exists())

    def test_unknown_backend_lists_the_choices(self):
        rc, _, err = self.cli("run", "--backend", "aider", "-d", str(self.proj), "x")
        self.assertEqual(rc, 2)
        self.assertIn("unknown backend 'aider'", err)
        self.assertIn("opencode", err)


class ChainAndRoutingTests(Base):
    def test_fallback_when_the_first_is_not_installed(self):
        (self.bin / "opencode").unlink()
        rc, out, err = self.cli("run", "--backend", "opencode,hermes", "-d", str(self.proj), "--learn", "off", "do it")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("opencode could not run", out)
        self.assertIn("trying hermes", out)
        self.assertEqual(len(self.calls("hermes")), 1)

    def test_fallback_when_the_first_does_not_finish(self):
        rc, out, err = self.cli("run", "--backend", "hermes,opencode", "-d", str(self.proj), "--learn", "off", "do it", FAKE_AGENT_FAIL="hermes")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("hermes did not finish; trying opencode", out)
        self.assertEqual((len(self.calls("hermes")), len(self.calls("opencode"))), (1, 1))

    def test_success_stops_the_chain(self):
        rc, _, _ = self.cli("run", "--backend", "hermes,opencode", "-d", str(self.proj), "--learn", "off", "do it")
        self.assertEqual((rc, len(self.calls("opencode"))), (0, 0))

    def test_chain_where_everything_fails(self):
        rc, out, _ = self.cli("run", "--backend", "hermes,opencode", "-d", str(self.proj), "--learn", "off", "x", FAKE_AGENT_FAIL="hermes,opencode")
        self.assertEqual(rc, 1)
        rc, _, err = self.cli("run", "--backend", "opencode,hermes", "-d", str(self.proj), "x", PATH=self.base_path)
        self.assertEqual(rc, 2)

    def test_auto_routing_with_only_cli_agents_installed(self):
        (self.bin / "claude").unlink()
        (self.bin / "aider").unlink()
        rc, out, err = self.cli("run", "--backend", "auto", "-d", str(self.proj), "--learn", "off", "add a feature")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("auto-routing: opencode > hermes", out)
        self.assertEqual((len(self.calls("opencode")), len(self.calls("hermes"))), (1, 0))

    def test_auto_prefers_the_builtin_agent_when_a_key_exists(self):
        with MockAPI([anthropic_text("done by onekey")]) as api:
            rc, out, err = self.cli("run", "--backend", "auto", "-d", str(self.proj), "--learn", "off", "explain the layout",
                                    ONEKEY_API_KEY=SECRET, ONEKEY_BASE_URL=api.url)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("auto-routing: builtin >", out)
        self.assertIn("done by onekey", out)
        self.assertEqual(self.calls("opencode"), [])

    def test_routing_rules_from_the_config(self):
        self.write_config(routing=[{"match": "review", "backend": "hermes"}])
        rc, out, _ = self.cli("do", "review", "--backend", "auto", "-d", str(self.proj), "--learn", "off")
        self.assertIn("auto-routing: hermes", out)
        self.assertEqual(len(self.calls("hermes")), 1)

    def test_dry_run_shows_the_order_and_first_backend(self):
        rc, out, _ = self.cli("run", "--backend", "hermes,opencode", "-d", str(self.proj), "--dry-run", "x")
        self.assertIn("backend order: hermes > opencode", out)
        self.assertIn("chat -q", out)
        self.assertEqual(self.calls("hermes"), [])

    def test_no_backend_available_for_auto(self):
        rc, _, err = self.cli("run", "--backend", "auto", "-d", str(self.proj), "x", PATH=self.base_path)
        self.assertEqual(rc, 2)
        self.assertIn("no agent backend is available", err)

    def test_auto_and_chains_work_in_background_jobs(self):
        rc, out, err = self.cli("bg", "--backend", "hermes,opencode", "-d", str(self.proj), "--learn", "off", "--no-notify", "background work")
        jid = re.search(r"started background job (\w{6})", out).group(1)
        rc, out, _ = self.cli("wait", jid, "--timeout", "40")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.store.load(jid).status, "done")
        self.assertIn("built_by_hermes.txt", self.store.load(jid).changed)


class ShellBackendTests(Base):
    def test_switch_backend_inside_the_session(self):
        with MockAPI([anthropic_text("native answer")]) as api:
            env = dict(ONEKEY_API_KEY=SECRET, ONEKEY_BASE_URL=api.url)
            rc, out, err = run_cli(["shell", "-d", str(self.proj), "--learn", "off"], dict(self.env, **env),
                                   inputs=["/backend", "/backend nonsense", "/backend hermes", "send this to hermes", "/harness", "/backend builtin", "hello native", "/exit"])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("unknown backend 'nonsense'", out)
        self.assertIn("backend: hermes", out)
        self.assertIn("hermes backend", out)
        self.assertEqual(self.calls("hermes")[0]["argv"][-1].rstrip().endswith("send this to hermes"), True)
        self.assertIn("agent backends", out)
        self.assertIn("native answer", out)


class CompareTests(Base):
    def script(self):
        return [anthropic_sse([], tool=("a", "write_file", {"path": "built_by_builtin.txt", "content": "builtin was here\n"})),
                anthropic_sse([], tool=("b", "finish", {"summary": "onekey built it"}))]

    def test_compare_races_agents_in_isolated_worktrees_then_pick_merges_one(self):
        with MockAPI(self.script()) as api:
            rc, out, err = self.cli("harness", "compare", "add the feature", "--backends", "builtin,claude,opencode", "-d", str(self.proj),
                                    "--learn", "off", ONEKEY_API_KEY=SECRET, ONEKEY_BASE_URL=api.url)
        self.assertEqual(rc, 0, out + err)
        for needle in ("racing 3 agent(s)", "builtin", "claude", "opencode", "compare ", "pick a winner", "onekey harness pick"):
            self.assertIn(needle, out)
        self.assertFalse((self.proj / "built_by_opencode.txt").exists())          # nothing touched the main checkout
        all_jobs = {j.backend: j for j in self.store.list()}
        self.assertEqual(set(all_jobs), {"builtin", "claude", "opencode"})
        self.assertTrue(all(j.status == "done" and j.commit for j in all_jobs.values()))
        self.assertEqual(len({j.args["harness_group"] for j in all_jobs.values()}), 1)
        self.assertEqual(len({j.branch for j in all_jobs.values()}), 3)
        rc, out, err = self.cli("harness", "pick", all_jobs["opencode"].id)
        self.assertEqual(rc, 0, out + err)
        self.assertTrue((self.proj / "built_by_opencode.txt").exists())
        self.assertFalse((self.proj / "claude_made.txt").exists())
        self.assertIn("kept the other attempts", out)
        self.assertNotIn(all_jobs["opencode"].branch, git(self.proj, "branch"))      # winner cleaned up
        self.assertIn(all_jobs["claude"].branch, git(self.proj, "branch"))            # others kept
        rc, out, err = self.cli("harness", "pick", all_jobs["claude"].id, "--discard-others")
        self.assertEqual(rc, 0, out + err)
        self.assertTrue((self.proj / "claude_made.txt").exists())
        self.assertIn("discarded 2 other attempt", out)          # the builtin attempt and the earlier winner's leftover record
        self.assertEqual([j.id for j in self.store.list() if j.backend == "builtin"], [])
        self.assertNotIn(all_jobs["builtin"].branch, git(self.proj, "branch"))

    def test_compare_skips_unavailable_backends_and_needs_a_task(self):
        (self.bin / "claude").unlink()
        rc, out, err = self.cli("harness", "compare", "add it", "--backends", "claude,opencode,hermes", "-d", str(self.proj), "--learn", "off")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("skipping claude", out)
        self.assertIn("racing 2 agent(s)", out)
        rc, _, err = self.cli("harness", "compare", "-d", str(self.proj))
        self.assertEqual(rc, 2)
        rc, _, err = self.cli("harness", "compare", "x", "--backends", "auto", "-d", str(self.proj))
        self.assertEqual(rc, 2)

    def test_compare_needs_a_git_repository(self):
        plain = self.root / "plain"
        plain.mkdir()
        rc, out, err = self.cli("harness", "compare", "x", "--backends", "opencode,hermes", "-d", str(plain))
        self.assertEqual(rc, 1)
        self.assertIn("git repository", err)

    def test_compare_dry_run_and_pick_validation(self):
        rc, out, _ = self.cli("harness", "compare", "x", "--backends", "opencode,hermes", "-d", str(self.proj), "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("each in its own git worktree", out)
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.cli("harness", "pick")[0], 2)
        self.assertEqual(self.cli("harness", "pick", "nosuch")[0], 2)

    def test_a_failing_contestant_does_not_stop_the_others(self):
        rc, out, err = self.cli("harness", "compare", "add it", "--backends", "opencode,hermes", "-d", str(self.proj), "--learn", "off",
                                FAKE_AGENT_FAIL="hermes")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("FAIL", out)
        statuses = {j.backend: j.status for j in self.store.list()}
        self.assertEqual(statuses, {"opencode": "done", "hermes": "failed"})


class PipelineTests(Base):
    def run_pipeline(self, *extra, **env):
        return self.cli("harness", "pipeline", "add the feature", "--planner", "hermes", "--builder", "opencode", "--reviewer", "hermes",
                        "-d", str(self.proj), "--learn", "off", *extra, **env)

    def test_plan_build_review_end_to_end(self):
        rc, out, err = self.run_pipeline()
        self.assertEqual(rc, 0, out + err)
        for needle in ("plan · hermes", "build · opencode", "review · hermes", "Review verdict: APPROVE", "merge it:  onekey merge"):
            self.assertIn(needle, out)
        hermes, opencode = self.calls("hermes"), self.calls("opencode")
        self.assertEqual((len(hermes), len(opencode)), (2, 1))                     # planner + reviewer, builder
        self.assertIn("numbered plan", hermes[0]["argv"][2])
        build_prompt = opencode[0]["argv"][1]
        self.assertIn("1. Edit the module", build_prompt)                           # the plan flowed into the build
        self.assertIn("Task: add the feature", build_prompt)
        build_job = next(j for j in self.store.list() if j.name.startswith("pipe-"))
        self.assertEqual(os.path.realpath(opencode[0]["cwd"]), os.path.realpath(build_job.run_cwd))
        self.assertEqual(os.path.realpath(hermes[1]["cwd"]), os.path.realpath(build_job.run_cwd))      # reviewer sees the build
        self.assertIn("VERDICT", hermes[1]["argv"][2])
        self.assertFalse((self.proj / "built_by_opencode.txt").exists())            # main checkout untouched until merge
        self.assertTrue(build_job.commit)
        rc, out, err = self.cli("merge", build_job.id)
        self.assertEqual(rc, 0, out + err)
        self.assertTrue((self.proj / "built_by_opencode.txt").exists())

    def test_reviewer_can_ask_for_changes(self):
        rc, out, _ = self.run_pipeline(FAKE_AGENT_VERDICT="VERDICT: CHANGES NEEDED")
        self.assertEqual(rc, 0)
        self.assertIn("CHANGES NEEDED", out)

    def test_no_review_flag(self):
        rc, out, _ = self.run_pipeline("--no-review")
        self.assertEqual(rc, 0)
        self.assertNotIn("review · ", out)
        self.assertEqual(len(self.calls("hermes")), 1)

    def test_failed_planner_stops_the_pipeline(self):
        rc, out, _ = self.run_pipeline(FAKE_AGENT_FAIL="hermes")
        self.assertEqual(rc, 1)
        self.assertEqual(self.calls("opencode"), [])

    def test_failed_builder_skips_review(self):
        rc, out, _ = self.run_pipeline(FAKE_AGENT_FAIL="opencode")
        self.assertEqual(rc, 1)
        self.assertEqual(len(self.calls("hermes")), 1)                              # only the planner ran

    def test_planner_that_writes_is_called_out(self):
        rc, out, _ = self.run_pipeline("--no-review", FAKE_AGENT_PLAN_WRITES="1")
        self.assertIn("changed files even though it was asked not to", out)

    def test_defaults_choose_backends_and_validation(self):
        rc, out, err = self.cli("harness", "pipeline", "add it", "-d", str(self.proj), "--dry-run")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("pipeline: plan=claude", out)
        self.assertIn("build=claude", out)               # no key here, so the built-in agent is unavailable
        self.assertIn("review=opencode", out)             # and the reviewer is a different backend than the builder
        rc, _, err = self.cli("harness", "pipeline", "x", "--planner", "nope", "-d", str(self.proj))
        self.assertEqual(rc, 2)
        rc, _, err = self.cli("harness", "pipeline", "x", "--builder", "opencode", "-d", str(self.proj), PATH=self.base_path)
        self.assertEqual(rc, 2)
        self.assertIn("no agent backend is available", err)
        self.assertEqual(self.cli("harness", "pipeline", "-d", str(self.proj))[0], 2)

    def test_risky_pipeline_needs_confirmation_in_advance(self):
        rc, _, err = self.cli("harness", "pipeline", "delete the old database and deploy to production", "--planner", "hermes",
                              "--builder", "opencode", "-d", str(self.proj))
        self.assertEqual(rc, 2)
        self.assertIn("looks risky", err)
        self.assertEqual(self.calls("hermes"), [])

    def test_builtin_agent_as_every_stage_in_a_pipeline(self):
        plan = [anthropic_text("1. create built_by_builtin.txt")]
        build = [anthropic_sse([], tool=("a", "write_file", {"path": "built_by_builtin.txt", "content": "x\n"})),
                 anthropic_sse([], tool=("b", "finish", {"summary": "built"}))]
        review = [anthropic_text("Looks right.\nVERDICT: APPROVE")]
        with MockAPI(plan + build + review) as api:
            rc, out, err = self.cli("harness", "pipeline", "add the file", "--planner", "builtin", "--builder", "builtin", "--reviewer", "builtin",
                                    "-d", str(self.proj), "--learn", "off", ONEKEY_API_KEY=SECRET, ONEKEY_BASE_URL=api.url)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Review verdict: APPROVE", out)
        bodies = [json.dumps(r[2]) for r in api.requests]
        self.assertIn("numbered plan", bodies[0])
        self.assertTrue(any("1. create built_by_builtin.txt" in b for b in bodies[1:]))
        planner_tools = {t["name"] for t in api.requests[0][2]["tools"]}
        self.assertNotIn("write_file", planner_tools)                               # the planning stage is genuinely read-only


if __name__ == "__main__":
    unittest.main()
