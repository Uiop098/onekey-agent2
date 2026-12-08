import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from onekey import engine
from onekey.providers import Credentials

def load_json(path):
    with open(path) as fh:
        return json.load(fh)


FAKE = str(Path(__file__).with_name("fake_engine.py"))
CREDS = Credentials("anthropic", "ANTHROPIC_API_KEY", "sk-ant-SECRET-VALUE", "m-1", "test")


class BuildTests(unittest.TestCase):
    def test_command_shape(self):
        cmd = engine.build_command(["eng"], CREDS, "do it")
        self.assertEqual(
            cmd,
            ["eng", "run", "--provider", "anthropic", "--model", "m-1",
             "--with-builtin", "developer", "--no-session", "-t", "do it"],
        )

    def test_session_and_resume(self):
        cmd = engine.build_command(["eng"], CREDS, "x", session="s1", resume=True, tools=())
        self.assertIn("-n", cmd)
        self.assertIn("-r", cmd)
        self.assertNotIn("--no-session", cmd)
        self.assertNotIn("--with-builtin", cmd)

    def test_key_never_in_argv(self):
        cmd = engine.build_command(["eng"], CREDS, "x", extra_args=["--flag"])
        self.assertFalse(any("SECRET" in part for part in cmd))
        self.assertIn("--flag", cmd)

    def test_env_injection(self):
        env = engine.build_env({"ONEKEY_API_KEY": "leak", "PATH": "/bin"}, CREDS, {"EXTRA_A": 1})
        self.assertEqual(env["ANTHROPIC_API_KEY"], "sk-ant-SECRET-VALUE")
        self.assertEqual(env["EXTRA_A"], "1")
        self.assertNotIn("ONEKEY_API_KEY", env)

    def test_display_masks_key(self):
        text = engine.display(["eng", "run"], CREDS, "sk-a...ue")
        self.assertNotIn("SECRET", text)
        self.assertIn("ANTHROPIC_API_KEY=", text)


class ResolveEngineTests(unittest.TestCase):
    def test_missing_config(self):
        with self.assertRaises(engine.EngineError):
            engine.resolve_engine({}, env={})

    def test_not_found(self):
        with self.assertRaises(engine.EngineError):
            engine.resolve_engine({"engine": "definitely-not-installed-xyz"}, env={})

    def test_env_beats_config_and_keeps_args(self):
        argv = engine.resolve_engine(
            {"engine": "nope"}, env={"ONEKEY_ENGINE": f"{sys.executable} {FAKE}"}
        )
        self.assertEqual(argv[1:], [FAKE])


class RunTests(unittest.TestCase):
    def _run(self, extra_env=None, timeout=None, cwd=None, tools=("developer",)):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "out.json")
            env = dict(os.environ, FAKE_ENGINE_OUT=out, **(extra_env or {}))
            env = engine.build_env(env, CREDS, {"EXTRA_FLAG": "on"})
            cmd = engine.build_command([sys.executable, FAKE], CREDS, "hello", tools=tools)
            rc = engine.run(cmd, env, cwd or d, timeout=timeout)
            recorded = load_json(out) if os.path.exists(out) else None
            return rc, recorded, d

    def test_real_subprocess(self):
        rc, rec, d = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(rec["env"]["ANTHROPIC_API_KEY"], "sk-ant-SECRET-VALUE")
        self.assertEqual(rec["env"]["EXTRA_FLAG"], "on")
        self.assertEqual(os.path.realpath(rec["cwd"]), os.path.realpath(d))
        self.assertEqual(rec["argv"][-2:], ["-t", "hello"])
        self.assertFalse(any("SECRET" in a for a in rec["argv"]))

    def test_exit_code_passthrough(self):
        rc, _, _ = self._run({"FAKE_ENGINE_RC": "3"})
        self.assertEqual(rc, 3)

    def test_timeout_returns_124(self):
        rc, _, _ = self._run({"FAKE_ENGINE_SLEEP": "5"}, timeout=0.5)
        self.assertEqual(rc, 124)


if __name__ == "__main__":
    unittest.main()
