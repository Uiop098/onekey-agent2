"""Stand-in engine used by the tests. Records how it was called."""
import json
import os
import sys
import time

if "--version" in sys.argv:
    print("fake-engine 1.0")
    sys.exit(0)

out = os.environ.get("FAKE_ENGINE_OUT")
if out:
    with open(out, "w") as fh:
        json.dump(
            {
                "argv": sys.argv[1:],
                "cwd": os.getcwd(),
                "env": {k: v for k, v in os.environ.items() if "KEY" in k or k.startswith("EXTRA_")},
            },
            fh,
        )
if os.environ.get("FAKE_ENGINE_SLEEP"):
    time.sleep(float(os.environ["FAKE_ENGINE_SLEEP"]))
print("agent finished")
sys.exit(int(os.environ.get("FAKE_ENGINE_RC", "0")))
