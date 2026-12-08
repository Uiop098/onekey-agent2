"""A stub with the same hooks as code_with_ai.py. Records what onekey's runner did to it."""
import json
import os
import sys

PROVIDERS = {
    "anthropic": {"name": "Anthropic", "env_var": "ANTHROPIC_API_KEY", "endpoint": "https://api.anthropic.com/v1/messages", "type": "anthropic"},
    "gemini": {"name": "Gemini", "env_var": "GEMINI_API_KEY", "endpoint": "https://generativelanguage.googleapis.com", "type": "gemini"},
    "openai": {"name": "OpenAI", "env_var": "OPENAI_API_KEY", "endpoint": "https://api.openai.com/v1/chat/completions", "type": "openai"},
    "groq": {"name": "Groq", "env_var": "GROQ_API_KEY", "endpoint": "https://api.groq.com/openai/v1/chat/completions", "type": "openai"},
    "custom": {"name": "Custom", "env_var": "OMNIROUTE_API_KEY", "endpoint": "http://127.0.0.1:20128/v1/chat/completions", "type": "openai"},
}
calls = []


def print_banner(name, model):
    calls.append(("banner", name, model))


def choose_startup_mode():
    calls.append(("original_chooser",))
    return "menu-chosen-by-user"


def ensure_ai_ready(session):
    calls.append(("original_ensure",))
    session["provider_key"] = "asked-the-user"


def main():
    session = {"provider_key": None, "provider": None, "api_key": None, "model": None}
    mode = choose_startup_mode()
    ensure_ai_ready(session)
    record = {"mode": mode, "session": {k: (v if k != "provider" else dict(v) if v else v) for k, v in session.items()},
              "calls": calls, "argv": sys.argv, "cwd": os.getcwd(),
              "env": {k: v for k, v in os.environ.items() if "KEY" in k or k.startswith("ONEKEY")},
              "providers": PROVIDERS}
    with open(os.environ["FAKE_CWAI_OUT"], "w") as fh:
        json.dump(record, fh)
    print("stub TUI ran")
