"""Loads the REAL bundled code_with_ai.py through onekey's runner and reports what the two hooks did.

Only third-party libraries that are not installed here are replaced by importable stand-ins, so this runs anywhere.
Usage: real_tui_smoke.py PROVIDER MODEL [ENDPOINT [LABEL]]   -> prints one JSON line
"""
import importlib.abc
import importlib.machinery
import importlib.util
import json
import os
import sys
import types
from pathlib import Path
from unittest import mock

ONEKEY = Path(__file__).resolve().parent.parent / "src" / "onekey"
FAKE = [n for n in ("prompt_toolkit", "telebot") if importlib.util.find_spec(n) is None]


class FakeMod(types.ModuleType):
    def __getattr__(self, attr):
        if attr.startswith("__"):
            raise AttributeError(attr)
        cls = type(attr, (), {"__init__": lambda self, *a, **k: None, "__call__": lambda self, *a, **k: None,
                              "__getattr__": lambda self, n: (_ for _ in ()).throw(AttributeError(n)) if n.startswith("__") else mock.MagicMock()})
        setattr(self, attr, cls)
        return cls


class FakeFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path, target=None):
        if name.split(".")[0] in FAKE:
            return importlib.machinery.ModuleSpec(name, self, is_package=True)

    def create_module(self, spec):
        m = FakeMod(spec.name)
        m.__path__ = []
        return m

    def exec_module(self, module):
        pass


sys.meta_path.insert(0, FakeFinder())
sys.path.insert(0, str(ONEKEY))
import cwai_runner as runner  # noqa: E402

captured = {}
real_load = runner.load


def load(path):
    mod = real_load(path)

    def fake_main():                      # stands in for the interactive loop and exercises both hooks on the REAL module
        session = {"provider_key": None, "provider": None, "api_key": None, "model": None}
        captured["mode"] = mod.choose_startup_mode()
        mod.ensure_ai_ready(session)
        captured["session"] = session
        captured["n_providers"] = len(mod.PROVIDERS)
        captured["env"] = sorted(k for k in os.environ if k.startswith("ONEKEY_CWAI"))
        captured["key_in_provider_env"] = os.environ.get(session["provider"].get("env_var", ""), "") == session["api_key"]

    mod.main = fake_main
    return mod


runner.load = load
os.environ.update(ONEKEY_CWAI_PROVIDER=sys.argv[1], ONEKEY_CWAI_MODEL=sys.argv[2], ONEKEY_CWAI_KEY="sk-ant-REALSMOKEKEY1234567890",
                  ONEKEY_CWAI_START="chat", ONEKEY_CWAI_ENDPOINT=sys.argv[3] if len(sys.argv) > 3 else "",
                  ONEKEY_CWAI_LABEL=sys.argv[4] if len(sys.argv) > 4 else "")
rc = runner.main([str(ONEKEY / "vendor" / "code_with_ai.py")])
s = captured.get("session", {})
print("RESULT " + json.dumps({"rc": rc, "faked": FAKE, "mode": captured.get("mode"), "provider_key": s.get("provider_key"), "model": s.get("model"),
                              "has_key": bool(s.get("api_key")), "name": (s.get("provider") or {}).get("name"),
                              "endpoint": (s.get("provider") or {}).get("endpoint"), "type": (s.get("provider") or {}).get("type"),
                              "leftover_onekey_env": captured.get("env"), "key_in_provider_env": captured.get("key_in_provider_env"),
                              "n_providers": captured.get("n_providers")}))
