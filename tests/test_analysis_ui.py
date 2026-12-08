import io
import subprocess
import tempfile
import unittest
from pathlib import Path

from onekey import analysis
from onekey.ui import UI, strip_ansi

from mock_api import MockAPI, anthropic_text
from onekey import llm


class ClassifyTests(unittest.TestCase):
    def cat(self, text):
        return analysis.analyze_task(text).category

    def test_categories(self):
        self.assertEqual(self.cat("fix the crash when saving"), "bugfix")
        self.assertEqual(self.cat("review the auth code"), "review")
        self.assertEqual(self.cat("explain how the router works"), "explain")
        self.assertEqual(self.cat("write unit tests for utils"), "tests")
        self.assertEqual(self.cat("add a dark mode toggle"), "feature")
        self.assertEqual(self.cat("refactor the parser"), "refactor")
        self.assertEqual(self.cat("improve the readme"), "docs")
        self.assertEqual(self.cat("hmm"), "general")

    def test_read_only_inference_and_mode(self):
        a = analysis.analyze_task("review the code")
        self.assertTrue(a.read_only)
        self.assertEqual(a.suggested_mode, "readonly")
        self.assertFalse(analysis.analyze_task("fix the bug").read_only)
        self.assertTrue(analysis.analyze_task("do the thing", read_only_hint=True).read_only)

    def test_risk(self):
        self.assertEqual(analysis.analyze_task("delete the old database and deploy to production").risk, "high")
        self.assertEqual(analysis.analyze_task("migrate the schema").risk, "medium")
        self.assertEqual(analysis.analyze_task("add a button").risk, "low")
        self.assertEqual(analysis.analyze_task("review code that deletes files").risk, "low")  # read-only

    def test_complexity_grows(self):
        simple = analysis.analyze_task("add a button")
        big = analysis.analyze_task("rewrite the entire app across all files, migrate the db, add tests, update docs, then deploy")
        self.assertEqual(simple.complexity, "simple")
        self.assertEqual(big.complexity, "complex")
        self.assertLess(simple.max_steps, big.max_steps)


class ScanTests(unittest.TestCase):
    def test_scan(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "app.py").write_text("print(1)\nprint(2)\n")
            (root / "util.py").write_text("x=1\n")
            (root / "web.js").write_text("let a;\n")
            (root / "README.md").write_text("hi")
            (root / "pyproject.toml").write_text("")
            (root / "tests").mkdir()
            (root / "tests" / "test_app.py").write_text("")
            (root / "node_modules").mkdir()
            (root / "node_modules" / "junk.js").write_text("x")
            info = analysis.scan_project(root)
        self.assertEqual(info.languages[0], "Python")
        self.assertIn("JavaScript", info.languages)
        self.assertTrue(info.has_tests and info.has_readme)
        self.assertEqual(info.manifests, ["pyproject.toml"])
        self.assertEqual(info.files, 6)
        self.assertGreaterEqual(info.lines, 4)
        self.assertIsNone(info.git_branch)

    def test_git_state(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "init", "-q", d], check=True)
            Path(d, "a.txt").write_text("x")
            info = analysis.scan_project(d)
        self.assertIsNotNone(info.git_branch)
        self.assertEqual(info.git_dirty, 1)


class PlanTests(unittest.TestCase):
    def test_parse_plan_variants(self):
        good = '```json\n{"summary":"s","steps":["a","b"],"files":["x.py"],"risks":[],"checks":["tests pass"]}\n```'
        p = analysis.parse_plan(good)
        self.assertEqual(p["steps"], ["a", "b"])
        self.assertIsNone(analysis.parse_plan("no json here"))
        self.assertIsNone(analysis.parse_plan("{broken"))
        self.assertEqual(analysis.parse_plan('{"steps": "oops"}')["steps"], [])
        self.assertEqual(len(analysis.parse_plan('{"steps": %s}' % list(range(20)).__repr__())["steps"]), 8)

    def test_ai_plan_via_client_and_failure(self):
        info = analysis.ProjectInfo(files=3)
        reply = '{"summary":"do it","steps":["one","two"],"files":[],"risks":["r"],"checks":["c"]}'
        with MockAPI([anthropic_text(reply), anthropic_text("sorry no json")]) as api:
            client = llm.AnthropicClient("k", "m", api.url, sleep=lambda s: None)
            a = analysis.analyze_task("add x", info)
            self.assertIsNotNone(analysis.ai_plan(client, "add x", info, a))
            self.assertEqual(a.plan_steps, ["one", "two"])
            self.assertIn("1. one", a.context_block())
            self.assertIsNone(analysis.ai_plan(client, "add x", info, analysis.analyze_task("add x")))


class UITests(unittest.TestCase):
    def test_plain_output_has_no_escape_codes(self):
        buf = io.StringIO()
        ui = UI(out=buf, color=False, unicode_ok=False)
        ui.panel("title", [("hello world " * 20, "bold"), ""])
        ui.step("read_file", "x.py")
        ui.result(True, "done")
        ui.result(False, "bad")
        ui.say("hi there")
        text = buf.getvalue()
        self.assertNotIn("\x1b", text)
        self.assertIn("+- title", text)
        self.assertIn("read_file", text)

    def test_colour_mode_and_panel_alignment(self):
        buf = io.StringIO()
        ui = UI(out=buf, color=True, unicode_ok=True)
        ui.panel("t", [("short", "green")])
        self.assertIn("\x1b[", buf.getvalue())
        widths = {len(l) for l in strip_ansi(buf.getvalue()).splitlines()}
        self.assertEqual(len(widths), 1)           # every row is the same width
        self.assertIn("╭", buf.getvalue())

    def test_long_lines_are_truncated(self):
        buf = io.StringIO()
        ui = UI(out=buf, color=False, unicode_ok=False)
        ui.step("run_command", "x" * 500)
        self.assertLessEqual(len(buf.getvalue().splitlines()[0]), ui.width())

    def test_no_color_env(self):
        import os
        from unittest import mock
        class Tty(io.StringIO):
            def isatty(self):
                return True
        with mock.patch.dict(os.environ, {"NO_COLOR": "1", "TERM": "xterm"}):
            self.assertFalse(UI(out=Tty()).color)
        with mock.patch.dict(os.environ, {"TERM": "xterm"}, clear=False):
            os.environ.pop("NO_COLOR", None)
            self.assertTrue(UI(out=Tty()).color)

    def test_spinner_is_noop_when_not_tty(self):
        ui = UI(out=io.StringIO(), color=False)
        with ui.spinner("x"):
            pass
        self.assertEqual(ui.out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
