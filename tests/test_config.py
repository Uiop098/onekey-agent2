import os
import stat
import tempfile
import unittest
from pathlib import Path

from onekey import config


class ConfigTests(unittest.TestCase):
    def test_roundtrip_and_permissions(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "sub" / "config.json"
            cfg = config.load(path)
            self.assertIsNone(cfg["provider"])
            cfg.update(provider="openai", api_key="sk-secret-value", extra_args=["--x"])
            config.save(cfg, path)
            again = config.load(path)
            self.assertEqual(again["provider"], "openai")
            self.assertEqual(again["extra_args"], ["--x"])
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_unknown_keys_dropped(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.json"
            path.write_text('{"provider": "groq", "junk": 1}')
            self.assertNotIn("junk", config.load(path))

    def test_corrupt_file_raises(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.json"
            path.write_text("{nope")
            with self.assertRaises(config.ConfigError):
                config.load(path)

    def test_mask(self):
        self.assertEqual(config.mask(None), "(none)")
        self.assertEqual(config.mask("short"), "***")
        masked = config.mask("sk-ant-1234567890abcdef")
        self.assertNotIn("1234567890", masked)
        self.assertTrue(masked.startswith("sk-a"))


if __name__ == "__main__":
    unittest.main()
