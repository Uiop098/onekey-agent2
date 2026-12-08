"""Stand-in for opencode / hermes / a custom CLI agent. Behaviour depends on the prompt it receives."""
import json
import os
import sys

argv = sys.argv[1:]
name = os.path.basename(sys.argv[0])
blob = "\n".join(argv)

out_dir = os.environ.get("FAKE_AGENT_DIR")
if out_dir:
    os.makedirs(out_dir, exist_ok=True)
    n = len([f for f in os.listdir(out_dir) if f.startswith(name + "-")])
    with open(os.path.join(out_dir, f"{name}-{n}.json"), "w") as fh:
        json.dump({"argv": argv, "cwd": os.getcwd(),
                   "env": {k: v for k, v in os.environ.items() if k.endswith(("_KEY", "_TOKEN")) or k in ("EXTRA_FLAG",)}}, fh)

if name in os.environ.get("FAKE_AGENT_FAIL", "").split(","):
    print(f"{name}: something went wrong")
    sys.exit(1)

if "numbered plan" in blob:
    if os.environ.get("FAKE_AGENT_PLAN_WRITES"):
        open("oops.txt", "w").write("a planner should not write\n")
    print("1. Edit the module")
    print("2. Add a test")
    print("Plan ready.")
elif "VERDICT" in blob:
    print("Reviewed the commit.")
    print(os.environ.get("FAKE_AGENT_VERDICT", "VERDICT: APPROVE"))
elif "read-only" in blob.lower():
    print(f"{name}: read-only pass, nothing changed")
else:
    open(f"built_by_{name}.txt", "w").write(f"{name} was here\n")
    print(f"{name}: working...")
    print(f"{name}: implemented the task")
