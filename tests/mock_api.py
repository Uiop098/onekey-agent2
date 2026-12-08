"""A tiny local HTTP server that plays the part of a model provider."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer


class MockAPI:
    """replies: queue used for POSTs. Items: dict (200 JSON), (status, dict), or ("sse", [events])."""

    def __init__(self, replies=None, models=None):
        self.replies = list(replies or [])
        self.models = models
        self.requests = []          # (path, lower-cased headers, body)
        self.connections = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                outer.connections += 1
                super().setup()

            def log_message(self, *a):
                pass

            def _send(self, status, payload, ctype="application/json"):
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                outer.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, None))
                if outer.models is None:
                    self._send(404, {"error": "no models"})
                else:
                    self._send(200, outer.models)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                outer.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                item = outer.replies.pop(0) if outer.replies else (500, {"error": "no scripted reply"})
                if isinstance(item, tuple) and item[0] == "sse":
                    lines = []
                    for ev in item[1]:
                        lines.append("data: " + (ev if isinstance(ev, str) else json.dumps(ev)) + "\n\n")
                    self._send(200, "".join(lines).encode(), "text/event-stream")
                    return
                status, payload = item if isinstance(item, tuple) else (200, item)
                self._send(status, payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


# -- Anthropic-shaped replies ------------------------------------------------

def anthropic_text(text):
    return {"content": [{"type": "text", "text": text}], "usage": {"input_tokens": 10, "output_tokens": 5}}


def anthropic_tool(name, args, text="", id="tu_1"):
    blocks = ([{"type": "text", "text": text}] if text else []) + [
        {"type": "tool_use", "id": id, "name": name, "input": args}]
    return {"content": blocks, "usage": {"input_tokens": 20, "output_tokens": 8}}


def anthropic_sse(text_parts=(), tool=None, usage=(30, 12, 5)):
    """tool = (id, name, args). usage = (input, output, cache_read)."""
    ev = [{"type": "message_start", "message": {"usage": {"input_tokens": usage[0], "cache_read_input_tokens": usage[2]}}}]
    idx = 0
    if text_parts:
        ev.append({"type": "content_block_start", "index": idx, "content_block": {"type": "text", "text": ""}})
        for part in text_parts:
            ev.append({"type": "content_block_delta", "index": idx, "delta": {"type": "text_delta", "text": part}})
        ev.append({"type": "content_block_stop", "index": idx})
        idx += 1
    if tool:
        tid, name, args = tool
        raw = json.dumps(args)
        ev.append({"type": "content_block_start", "index": idx,
                   "content_block": {"type": "tool_use", "id": tid, "name": name, "input": {}}})
        mid = len(raw) // 2
        for chunk in (raw[:mid], raw[mid:]):
            ev.append({"type": "content_block_delta", "index": idx, "delta": {"type": "input_json_delta", "partial_json": chunk}})
        ev.append({"type": "content_block_stop", "index": idx})
    ev.append({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": usage[1]}})
    ev.append({"type": "message_stop"})
    return ("sse", ev)


# -- OpenAI-shaped replies ---------------------------------------------------

def openai_text(text):
    return {"choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5}}


def openai_tool(name, args, id="call_1", raw_args=None):
    return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
        {"id": id, "type": "function",
         "function": {"name": name, "arguments": raw_args if raw_args is not None else json.dumps(args)}}]}}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 8}}


def openai_sse(text_parts=(), tool=None, usage=(25, 9)):
    ev = []
    for part in text_parts:
        ev.append({"choices": [{"index": 0, "delta": {"content": part}}]})
    if tool:
        tid, name, args = tool
        raw = json.dumps(args)
        mid = len(raw) // 2
        ev.append({"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": tid, "type": "function", "function": {"name": name, "arguments": raw[:mid]}}]}}]})
        ev.append({"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": raw[mid:]}}]}}]})
    ev.append({"choices": [], "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]}})
    ev.append("[DONE]")
    return ("sse", ev)
