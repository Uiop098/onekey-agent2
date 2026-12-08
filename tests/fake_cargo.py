"""Stand-in for `cargo build --release -p goose-cli`: produces target/release/goose."""
import json
import os
import shutil
import sys

if os.environ.get("FAKE_CARGO_FAIL"):
    print("error: could not compile `goose-cli`", file=sys.stderr)
    sys.exit(101)
json.dump(sys.argv[1:], open("cargo-args.json", "w"))
target = os.path.join("target", "release")
os.makedirs(target, exist_ok=True)
here = os.environ.get("FAKE_GOOSE_SRC")
src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_goose.py")
dest = os.path.join(target, "goose")
with open(dest, "w") as fh:
    fh.write(f"#!{sys.executable}\n" + open(os.environ.get("FAKE_GOOSE_SRC") or src).read())
os.chmod(dest, 0o755)
