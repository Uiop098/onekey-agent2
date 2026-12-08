"""Stand-in for the `claude` executable. Emits stream-json like Claude Code's headless mode."""
import json
import os
import sys
import time

argv = sys.argv[1:]
if "--version" in argv:
    print(os.environ.get("FAKE_CLAUDE_VERSION", "2.1.300 (Claude Code)"))
    sys.exit(0)
if argv[:2] == ["auth", "status"]:
    logged = os.environ.get("FAKE_CLAUDE_LOGGED_IN", "1") == "1"
    print(json.dumps({"loggedIn": logged}))
    sys.exit(0 if logged else 1)

out = os.environ.get("FAKE_CLAUDE_OUT")
if out:
    with open(out, "w") as fh:
        json.dump({"argv": argv, "cwd": os.getcwd(),
                   "env": {k: v for k, v in os.environ.items() if k.endswith(("_KEY", "_TOKEN", "_SECRET")) or k.startswith("ANTHROPIC")}}, fh)

mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")
emit = lambda obj: print(json.dumps(obj), flush=True)
sid = "11111111-2222-3333-4444-555555555555"

emit({"type": "system", "subtype": "init", "session_id": sid, "model": "claude-sonnet-fake", "tools": ["Read", "Edit", "Bash"]})
if mode == "slow":
    for i in range(600):
        emit({"type": "assistant", "message": {"content": [{"type": "text", "text": f"working {i}"}]}})
        time.sleep(0.2)
if mode == "crash":
    print("Error: something exploded", flush=True)
    sys.exit(3)

emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "Looking at the project first."},
                                                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "README.md"}}]}})
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "# readme text"}]}})
target = os.path.join(os.getcwd(), "claude_made.txt")
with open(target, "w") as fh:
    fh.write("made by fake claude\n")
emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t2", "name": "Write", "input": {"file_path": target, "content": "made by fake claude\n"}}]}})
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t2", "content": [{"type": "text", "text": "File created"}]}]}})
emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t3", "name": "Bash", "input": {"command": "python3 -m unittest"}}]}})
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t3", "content": "OK", "is_error": False}]}})
emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t4", "name": "Bash", "input": {"command": "rm -rf /"}}]}})
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t4", "content": "permission denied", "is_error": True}]}})
if mode == "error":
    emit({"type": "result", "subtype": "error_max_turns", "is_error": True, "num_turns": 9, "session_id": sid, "total_cost_usd": 0.5, "duration_ms": 900})
    sys.exit(1)
emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "All done."}]}})
emit({"type": "result", "subtype": "success", "is_error": False, "num_turns": 4, "result": "Created claude_made.txt and verified it.",
      "session_id": sid, "total_cost_usd": 0.0123, "duration_ms": 1500})
