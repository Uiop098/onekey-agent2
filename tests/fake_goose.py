"""Stand-in for the `goose` executable: `goose run ...` as an agent, `goose mcp NAME` as an MCP stdio server."""
import json
import os
import sys

argv = sys.argv[1:]

if argv[:1] == ["--version"]:
    print("goose 1.99.0")
    sys.exit(0)

if argv[:1] == ["mcp"]:
    name = argv[1] if len(argv) > 1 else ""
    tools = [{"name": "web_scrape", "description": "Fetch a web page", "inputSchema": {
        "type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}]
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        m = msg["method"]
        if m == "initialize":
            result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "goose-" + name, "version": "1"}}
        elif m == "tools/list":
            result = {"tools": tools}
        elif m == "tools/call":
            url = msg["params"]["arguments"].get("url", "")
            result = {"content": [{"type": "text", "text": f"scraped {url} via goose {name}"}]}
        else:
            print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "error": {"message": "unknown method"}}), flush=True)
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
    sys.exit(0)

out_dir = os.environ.get("FAKE_AGENT_DIR")
if out_dir:
    os.makedirs(out_dir, exist_ok=True)
    n = len([f for f in os.listdir(out_dir) if f.startswith("goose-")])
    with open(os.path.join(out_dir, f"goose-{n}.json"), "w") as fh:
        json.dump({"argv": argv, "cwd": os.getcwd(),
                   "env": {k: v for k, v in os.environ.items() if k.endswith(("_KEY", "_TOKEN")) or k.startswith(("GOOSE_", "OLLAMA_"))}}, fh)

if "goose" in os.environ.get("FAKE_AGENT_FAIL", "").split(","):
    print("goose: provider error")
    sys.exit(1)
blob = "\n".join(argv)
print("goose: starting")
if "read-only task" not in blob:
    open("built_by_goose.txt", "w").write("goose was here\n")
print("goose: done")
