import sys
import tempfile
import unittest
from pathlib import Path

from onekey import mcp
from onekey.tools import Sandbox

FAKE = str(Path(__file__).with_name("fake_mcp.py"))


class MCPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sb = Sandbox(self.tmp.name)
        self.warnings = []
        self.servers = mcp.register_servers(self.sb, {"fake": {"command": [sys.executable, FAKE]}}, self.warnings.append)
        self.addCleanup(lambda: [s.close() for s in self.servers])

    def test_tools_are_registered_with_schemas(self):
        self.assertEqual(self.warnings, [])
        names = {s["name"] for s in self.sb.specs()}
        self.assertIn("mcp__fake__echo", names)
        spec = next(s for s in self.sb.specs() if s["name"] == "mcp__fake__echo")
        self.assertEqual(spec["parameters"]["required"], ["text"])
        self.assertEqual(self.sb.kind_of("mcp__fake__echo"), "mcp")

    def test_call_success_error_and_trimming(self):
        self.assertEqual(self.sb.execute("mcp__fake__echo", {"text": "hi"}), ("echo: hi", False))
        out, err = self.sb.execute("mcp__fake__boom", {})
        self.assertEqual((out, err), ("it broke", True))
        out, err = self.sb.execute("mcp__fake__big", {})
        self.assertFalse(err)
        self.assertLess(len(out), 9000)
        self.assertIn("trimmed", out)

    def test_permissions_apply(self):
        self.sb.mode = "readonly"
        out, err = self.sb.execute("mcp__fake__echo", {"text": "x"})
        self.assertTrue(err)
        self.sb.mode = "ask"
        asked = []
        self.sb.approver = lambda k, d: (asked.append((k, d)), "yes")[1]
        self.assertFalse(self.sb.execute("mcp__fake__echo", {"text": "x"})[1])
        self.assertEqual(asked, [("mcp", "fake.echo")])

    def test_bad_servers_warn_instead_of_crashing(self):
        w = []
        started = mcp.register_servers(self.sb, {"nope": {"command": ["definitely-not-a-real-binary-xyz"]}, "empty": {}}, w.append)
        self.assertEqual(started, [])
        self.assertEqual(len(w), 2)

    def test_timeout_when_server_is_silent(self):
        server = mcp.MCPServer("silent", [sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.5)
        with self.assertRaises(mcp.MCPError):
            server.start()
        server.close()

    def test_server_environment_is_scrubbed_of_secrets(self):
        import os
        os.environ["SOME_API_KEY"] = "leak-me"
        self.addCleanup(lambda: os.environ.pop("SOME_API_KEY", None))
        server = mcp.MCPServer("x", ["true"], env={"EXPLICIT_TOKEN": "given-on-purpose"})
        self.assertNotIn("SOME_API_KEY", server.env)
        self.assertEqual(server.env["EXPLICIT_TOKEN"], "given-on-purpose")


if __name__ == "__main__":
    unittest.main()
