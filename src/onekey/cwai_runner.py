"""Starts the bundled Code With AI TUI with settings supplied by onekey. Standard library only; run as a script:

    python cwai_runner.py /path/to/code_with_ai.py

It loads the script as a module (so nothing runs yet), swaps two start-up hooks so the TUI opens already connected,
then calls the script's own main(). The script itself is never modified.
"""

import importlib.util
import os
import sys

REQUIRED = ("PROVIDERS", "ensure_ai_ready", "choose_startup_mode", "print_banner", "main")


def load(script):
    spec = importlib.util.spec_from_file_location("code_with_ai", script)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["code_with_ai"] = mod
    spec.loader.exec_module(mod)
    return mod


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print("usage: cwai_runner.py SCRIPT", file=sys.stderr)
        return 2
    script = argv[0]
    # take the secrets out of the environment before the script (and anything it starts) can see them there
    provider = os.environ.pop("ONEKEY_CWAI_PROVIDER", "")
    model = os.environ.pop("ONEKEY_CWAI_MODEL", "") or "auto"
    endpoint = os.environ.pop("ONEKEY_CWAI_ENDPOINT", "")
    key = os.environ.pop("ONEKEY_CWAI_KEY", "")
    label = os.environ.pop("ONEKEY_CWAI_LABEL", "")
    start = os.environ.pop("ONEKEY_CWAI_START", "chat")
    sys.argv = [script]

    mod = load(script)
    missing = [n for n in REQUIRED if not hasattr(mod, n)]
    if missing:
        print(f"{script} does not look like the expected Code With AI script (missing: {', '.join(missing)}). "
              "Use a compatible version with --script, or update onekey.", file=sys.stderr)
        return 3

    if provider:
        if provider not in mod.PROVIDERS:
            print(f"the TUI has no provider '{provider}'", file=sys.stderr)
            return 3
        prov = dict(mod.PROVIDERS[provider])
        if endpoint:
            prov["endpoint"] = endpoint
        if label:
            prov["name"] = label
        mod.PROVIDERS[provider] = prov
        if prov.get("env_var") and key:
            os.environ[prov["env_var"]] = key            # anything that looks the key up the usual way finds it

        def ensure_ai_ready(session):
            if session.get("provider_key") and session.get("api_key"):
                return
            session["provider_key"], session["provider"] = provider, prov
            session["api_key"], session["model"] = key, model
            mod.print_banner(prov.get("name", provider), model)

        mod.ensure_ai_ready = ensure_ai_ready
    if start != "menu":
        mod.choose_startup_mode = lambda: start
    mod.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
