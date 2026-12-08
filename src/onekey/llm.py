"""Talk to any model over HTTP using only the standard library.

* Anthropic-style and OpenAI-style APIs, hosted or local (Ollama, LM Studio, llama.cpp, vLLM...)
* Streaming (SSE) with live text callbacks, keep-alive connections, retries, key rotation
* Prompt caching for Anthropic
* Tool calling through text for models that do not support native tools

Conversation state is neutral and converted per provider:
  {"role": "user", "text": str}
  {"role": "assistant", "text": str, "tool_calls": [ToolCall]}
  {"role": "tool", "results": [{"id", "name", "content", "is_error"}]}
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import ssl
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable, List, Optional


class LLMError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict


@dataclass
class Reply:
    text: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0


# --------------------------------------------------------------------------
# transport: keep-alive HTTP with retries and key rotation
# --------------------------------------------------------------------------

def _is_private_host(host: str) -> bool:
    if host in ("localhost",) or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private
    except ValueError:
        return False


class Transport:
    RETRY = (408, 429, 500, 502, 503, 504, 529)

    def __init__(self, base_url, keys, header_fn, timeout=120, sleep=time.sleep, retries=3):
        parts = urllib.parse.urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise LLMError(f"invalid endpoint: {base_url!r}")
        self.scheme, self.host = parts.scheme, parts.hostname
        self.port = parts.port or (443 if parts.scheme == "https" else 80)
        self.prefix = parts.path.rstrip("/")
        self.keys = [k for k in keys if k]
        self.ki = 0
        self.header_fn = header_fn
        self.timeout, self.sleep, self.retries = timeout, sleep, retries
        self.conn = None
        if (self.scheme == "http" and self.keys and not _is_private_host(self.host)
                and not os.environ.get("ONEKEY_ALLOW_INSECURE")):
            raise LLMError(
                f"refusing to send an API key over plain http to {self.host}. "
                "Use https, or set ONEKEY_ALLOW_INSECURE=1 if you really mean it."
            )

    @property
    def key(self) -> str:
        return self.keys[self.ki] if self.keys else ""

    def _redact(self, text: str) -> str:
        for k in self.keys:
            if len(k) > 6:
                text = text.replace(k, "***")
        return text

    def _connect(self):
        if self.conn is None:
            if self.scheme == "https":
                self.conn = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout,
                                                        context=ssl.create_default_context())
            else:
                self.conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        return self.conn

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except OSError:
                pass
            self.conn = None

    def _send(self, method, path, body):
        headers = dict(self.header_fn(self.key))
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        headers["Accept"] = "text/event-stream, application/json"
        last_exc = None
        for fresh in (False, True):          # one silent retry for a stale keep-alive socket
            try:
                conn = self._connect()
                conn.request(method, self.prefix + path, body=data, headers=headers)
                return conn.getresponse()
            except (http.client.HTTPException, OSError) as exc:
                last_exc = exc
                self.close()
        raise last_exc

    def request(self, method, path, body=None):
        """Returns an open response (status < 400). Handles retries and rotation."""
        last = "unknown error"
        rotations = 0
        attempt = 0
        while True:
            try:
                resp = self._send(method, path, body)
            except (http.client.HTTPException, OSError) as exc:
                last = f"network error: {exc}"
                if attempt < self.retries:
                    self.sleep(min(2 ** attempt, 8)); attempt += 1
                    continue
                raise LLMError(last) from None
            if resp.status < 400:
                return resp
            text = self._redact(resp.read().decode("utf-8", "replace"))[:600]
            self.close() if resp.will_close else None
            last = f"HTTP {resp.status} from provider: {text}"
            if resp.status in (401, 403, 429) and len(self.keys) > 1 and rotations < len(self.keys) - 1:
                self.ki = (self.ki + 1) % len(self.keys)
                rotations += 1
                continue
            if resp.status in self.RETRY and attempt < self.retries:
                delay = min(2 ** attempt, 8)
                ra = resp.getheader("Retry-After")
                if ra and ra.isdigit():
                    delay = min(int(ra), 20)
                self.sleep(delay); attempt += 1
                continue
            raise LLMError(last, resp.status)

    def json(self, method, path, body=None):
        resp = self.request(method, path, body)
        try:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw)
        except ValueError:
            raise LLMError("provider returned something that is not JSON") from None
        finally:
            if resp.will_close:
                self.close()

    def sse(self, resp):
        """Yield decoded JSON objects from a server-sent-event response, then drain it
        so the keep-alive connection is clean for the next request."""
        try:
            while True:
                line = resp.readline()
                if not line:
                    return
                line = line.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    return
                try:
                    yield json.loads(payload)
                except ValueError:
                    continue
        except (http.client.HTTPException, OSError) as exc:
            self.close()
            raise LLMError(f"stream interrupted: {exc}") from None
        finally:
            try:
                resp.read()
            except (http.client.HTTPException, OSError):
                self.close()


def _is_sse(resp) -> bool:
    return "text/event-stream" in (resp.getheader("Content-Type") or "")


# --------------------------------------------------------------------------
# Anthropic messages API
# --------------------------------------------------------------------------

class AnthropicClient:
    protocol = "anthropic"

    def __init__(self, keys, model, base_url="https://api.anthropic.com", timeout=120, sleep=time.sleep, cache=True):
        self.model, self.cache = model, cache
        self.transport = Transport(
            base_url, keys,
            lambda k: {"x-api-key": k, "anthropic-version": "2023-06-01"}, timeout, sleep)

    @staticmethod
    def to_wire(messages):
        out = []
        for m in messages:
            if m["role"] == "user":
                out.append({"role": "user", "content": m["text"]})
            elif m["role"] == "assistant":
                blocks = []
                if m["text"]:
                    blocks.append({"type": "text", "text": m["text"]})
                for tc in m.get("tool_calls") or []:
                    blocks.append({"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.args})
                out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "(no output)"}]})
            else:
                out.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": r["id"], "content": r["content"],
                     "is_error": bool(r["is_error"])} for r in m["results"]]})
        return out

    def _body(self, system, messages, tools, stream):
        wire = self.to_wire(messages)
        if self.cache and wire:
            last = wire[-1]
            if isinstance(last["content"], str):
                last["content"] = [{"type": "text", "text": last["content"]}]
            last["content"][-1]["cache_control"] = {"type": "ephemeral"}
        body = {"model": self.model, "max_tokens": 8192, "messages": wire,
                "system": [{"type": "text", "text": system, **({"cache_control": {"type": "ephemeral"}} if self.cache else {})}]}
        if tools:
            specs = [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]} for t in tools]
            if self.cache:
                specs[-1]["cache_control"] = {"type": "ephemeral"}
            body["tools"] = specs
        if stream:
            body["stream"] = True
        return body

    def chat(self, system, messages, tools=None, on_text: Optional[Callable] = None) -> Reply:
        stream = on_text is not None
        resp = self.transport.request("POST", "/v1/messages", self._body(system, messages, tools, stream))
        if _is_sse(resp):                       # some proxies stream even when not asked to
            return self._read_stream(resp, on_text or (lambda t: None))
        try:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        except ValueError:
            raise LLMError("provider returned something that is not JSON") from None
        reply = Reply()
        for block in data.get("content", []):
            if block.get("type") == "text":
                reply.text += block.get("text", "")
            elif block.get("type") == "tool_use":
                reply.tool_calls.append(ToolCall(block["id"], block["name"], block.get("input") or {}))
        self._usage(reply, data.get("usage", {}))
        if on_text and reply.text:
            on_text(reply.text)
        return reply

    @staticmethod
    def _usage(reply, usage):
        cached = usage.get("cache_read_input_tokens", 0) or 0
        created = usage.get("cache_creation_input_tokens", 0) or 0
        if "input_tokens" in usage:
            reply.input_tokens = (usage.get("input_tokens", 0) or 0) + cached + created
        if "cache_read_input_tokens" in usage:
            reply.cached_tokens = cached
        if usage.get("output_tokens"):
            reply.output_tokens = usage["output_tokens"]

    def _read_stream(self, resp, on_text) -> Reply:
        reply, blocks = Reply(), {}
        for ev in self.transport.sse(resp):
            kind = ev.get("type")
            if kind == "message_start":
                self._usage(reply, ev.get("message", {}).get("usage", {}))
            elif kind == "content_block_start":
                cb = ev.get("content_block", {})
                blocks[ev.get("index")] = {"type": cb.get("type"), "id": cb.get("id"), "name": cb.get("name"), "json": ""}
            elif kind == "content_block_delta":
                d, b = ev.get("delta", {}), blocks.setdefault(ev.get("index"), {"type": "text", "json": ""})
                if d.get("type") == "text_delta":
                    reply.text += d.get("text", "")
                    on_text(d.get("text", ""))
                elif d.get("type") == "input_json_delta":
                    b["json"] += d.get("partial_json", "")
            elif kind == "message_delta":
                self._usage(reply, ev.get("usage", {}))
            elif kind == "error":
                raise LLMError("provider error: " + str(ev.get("error", {}).get("message", ev)))
        for idx in sorted(k for k in blocks if k is not None):
            b = blocks[idx]
            if b.get("type") == "tool_use":
                try:
                    args = json.loads(b["json"] or "{}")
                    if not isinstance(args, dict):
                        raise ValueError
                except ValueError:
                    args = {"__error__": "arguments were not valid JSON"}
                reply.tool_calls.append(ToolCall(b["id"], b["name"], args))
        return reply

    def list_models(self):
        data = self.transport.json("GET", "/v1/models")
        return sorted(m.get("id", "") for m in data.get("data", []) if m.get("id"))


# --------------------------------------------------------------------------
# OpenAI-compatible chat completions (hosted and local)
# --------------------------------------------------------------------------

class OpenAICompatClient:
    protocol = "openai"

    def __init__(self, keys, model, base_url, timeout=120, sleep=time.sleep):
        self.model = model
        self.usage_opt = True
        self.transport = Transport(
            base_url, keys, lambda k: {"Authorization": f"Bearer {k}"} if k else {}, timeout, sleep)

    @staticmethod
    def to_wire(system, messages):
        out = [{"role": "system", "content": system}]
        for m in messages:
            if m["role"] == "user":
                out.append({"role": "user", "content": m["text"]})
            elif m["role"] == "assistant":
                msg = {"role": "assistant", "content": m["text"] or None}
                if m.get("tool_calls"):
                    msg["tool_calls"] = [{"id": tc.id, "type": "function",
                                          "function": {"name": tc.name, "arguments": json.dumps(tc.args)}}
                                         for tc in m["tool_calls"]]
                out.append(msg)
            else:
                for r in m["results"]:
                    out.append({"role": "tool", "tool_call_id": r["id"], "content": r["content"]})
        return out

    def _body(self, system, messages, tools, stream):
        body = {"model": self.model, "messages": self.to_wire(system, messages)}
        if tools:
            body["tools"] = [{"type": "function", "function": {
                "name": t["name"], "description": t["description"], "parameters": t["parameters"]}} for t in tools]
        if stream:
            body["stream"] = True
            if self.usage_opt:
                body["stream_options"] = {"include_usage": True}
        return body

    def chat(self, system, messages, tools=None, on_text: Optional[Callable] = None) -> Reply:
        stream = on_text is not None
        try:
            resp = self.transport.request("POST", "/chat/completions", self._body(system, messages, tools, stream))
        except LLMError as exc:
            if stream and self.usage_opt and exc.status in (400, 422) and "stream_options" in str(exc):
                self.usage_opt = False                      # server rejects the usage option; retry without it
                resp = self.transport.request("POST", "/chat/completions", self._body(system, messages, tools, stream))
            else:
                raise
        if _is_sse(resp):                       # some proxies stream even when not asked to
            return self._read_stream(resp, on_text or (lambda t: None))
        try:
            data = json.loads(resp.read().decode("utf-8", "replace"))
            msg = data["choices"][0]["message"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise LLMError("unexpected response from provider") from None
        reply = Reply(text=msg.get("content") or "")
        for i, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function", {})
            reply.tool_calls.append(ToolCall(tc.get("id") or f"call_{i}", fn.get("name", ""), self._args(fn.get("arguments"))))
        usage = data.get("usage") or {}
        reply.input_tokens, reply.output_tokens = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
        if on_text and reply.text:
            on_text(reply.text)
        return reply

    @staticmethod
    def _args(raw):
        if isinstance(raw, dict):
            return raw
        try:
            args = json.loads(raw or "{}")
            if not isinstance(args, dict):
                raise ValueError
            return args
        except ValueError:
            return {"__error__": "arguments were not valid JSON"}

    def _read_stream(self, resp, on_text) -> Reply:
        reply, calls = Reply(), {}
        for ev in self.transport.sse(resp):
            if ev.get("error"):
                raise LLMError("provider error: " + str(ev["error"].get("message", ev["error"]) if isinstance(ev["error"], dict) else ev["error"]))
            usage = ev.get("usage")
            if usage:
                reply.input_tokens = usage.get("prompt_tokens", reply.input_tokens)
                reply.output_tokens = usage.get("completion_tokens", reply.output_tokens)
            for choice in ev.get("choices") or []:
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    reply.text += delta["content"]
                    on_text(delta["content"])
                for tc in delta.get("tool_calls") or []:
                    slot = calls.setdefault(tc.get("index", 0), {"id": None, "name": "", "args": ""})
                    slot["id"] = tc.get("id") or slot["id"]
                    fn = tc.get("function") or {}
                    slot["name"] += fn.get("name") or ""
                    slot["args"] += fn.get("arguments") or ""
        for i in sorted(calls):
            c = calls[i]
            reply.tool_calls.append(ToolCall(c["id"] or f"call_{i}", c["name"], self._args(c["args"])))
        return reply

    def list_models(self):
        data = self.transport.json("GET", "/models")
        items = data.get("data", data.get("models", [])) if isinstance(data, dict) else data
        names = []
        for m in items or []:
            name = m.get("id") or m.get("name") or m.get("model") if isinstance(m, dict) else str(m)
            if name:
                names.append(name)
        return sorted(names)


# --------------------------------------------------------------------------
# tools through plain text (for models without native tool calling)
# --------------------------------------------------------------------------

_FENCE = re.compile(r"```(?:tool|json)?[ \t]*\n(\{.*?\})[ \t]*\n?```", re.S)


def tool_protocol(tools) -> str:
    lines = ["You can use tools. To call a tool, reply with a fenced block exactly like this:",
             "```tool", '{"name": "TOOL_NAME", "arguments": {"param": "value"}}', "```",
             "You may include several blocks in one reply. Write nothing after the last block;",
             "the results will come back in the next message. When no tool is needed, just answer.",
             "", "Available tools (JSON schema for the arguments):"]
    for t in tools:
        lines.append(f"- {t['name']}: {t['description']}")
        lines.append("  " + json.dumps(t["parameters"], separators=(",", ":")))
    return "\n".join(lines)


def parse_tool_blocks(text: str, names) -> tuple:
    """Returns (text_without_blocks, [ToolCall])."""
    calls, n = [], 0

    def take(raw):
        nonlocal n
        try:
            obj = json.loads(raw)
        except ValueError:
            return False
        if not isinstance(obj, dict) or obj.get("name") not in names:
            return False
        args = obj.get("arguments", obj.get("args", obj.get("input", {})))
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"__error__": "arguments were not valid JSON"}
        if not isinstance(args, dict):
            args = {"__error__": "arguments must be an object"}
        n += 1
        calls.append(ToolCall(f"pt_{n}", obj["name"], args))
        return True

    def repl(m):
        return "" if take(m.group(1)) else m.group(0)

    cleaned = _FENCE.sub(repl, text)
    if not calls:                                   # whole reply is a bare JSON call
        stripped = text.strip()
        if stripped.startswith("{") and stripped.endswith("}") and take(stripped):
            cleaned = ""
    return cleaned.strip(), calls


class _FenceFilter:
    """Hides ```tool blocks from live output while still collecting the full text."""
    MARK = "```tool"

    def __init__(self, emit):
        self.emit, self.buf, self.muted = emit, "", False

    def feed(self, s):
        if self.muted:
            return
        self.buf += s
        i = self.buf.find(self.MARK)
        if i >= 0:
            if i > 0:
                self.emit(self.buf[:i])
            self.buf, self.muted = "", True
            return
        keep = len(self.MARK) - 1
        if len(self.buf) > keep:
            self.emit(self.buf[:-keep])
            self.buf = self.buf[-keep:]

    def flush(self):
        if not self.muted and self.buf:
            self.emit(self.buf)
        self.buf = ""


def _to_text_messages(messages):
    out = []
    for m in messages:
        if m["role"] == "user":
            out.append({"role": "user", "text": m["text"]})
        elif m["role"] == "assistant":
            text = m["text"] or ""
            for tc in m.get("tool_calls") or []:
                text += "\n```tool\n" + json.dumps({"name": tc.name, "arguments": tc.args}) + "\n```"
            out.append({"role": "assistant", "text": text.strip() or "(no output)", "tool_calls": []})
        else:
            body = "\n\n".join(f"[{r['name']}]{' (error)' if r['is_error'] else ''}\n{r['content']}" for r in m["results"])
            out.append({"role": "user", "text": "Tool results:\n" + body})
    return out


class AdaptiveClient:
    """Native tools when the model supports them, text tools otherwise."""

    def __init__(self, inner, tool_mode="auto", on_switch: Optional[Callable] = None):
        self.inner, self.mode, self.on_switch = inner, tool_mode, on_switch
        self.prompt_mode = tool_mode == "prompt"

    @property
    def model(self):
        return self.inner.model

    @property
    def transport(self):
        return self.inner.transport

    def list_models(self):
        return self.inner.list_models()

    def chat(self, system, messages, tools=None, on_text=None) -> Reply:
        if not tools:
            return self.inner.chat(system, messages, None, on_text)
        if not self.prompt_mode:
            try:
                return self.inner.chat(system, messages, tools, on_text)
            except LLMError as exc:
                low = str(exc).lower()
                if self.mode != "auto" or exc.status not in (400, 404, 422, 500) or not any(
                        w in low for w in ("tool", "function")):
                    raise
                self.prompt_mode = True
                if self.on_switch:
                    self.on_switch()
        names = {t["name"] for t in tools}
        filt = _FenceFilter(on_text) if on_text else None
        reply = self.inner.chat(system + "\n\n" + tool_protocol(tools), _to_text_messages(messages), None,
                                filt.feed if filt else None)
        if filt:
            filt.flush()
        reply.text, reply.tool_calls = parse_tool_blocks(reply.text, names)
        return reply


def make_client(creds, *, tool_mode="auto", on_switch=None, sleep=time.sleep, cache=True):
    timeout = float(os.environ.get("ONEKEY_TIMEOUT") or (600 if creds.local else 120))
    keys = list(creds.keys) or ([creds.api_key] if creds.api_key else [])
    if not creds.base_url:
        raise LLMError(
            f"No endpoint known for provider '{creds.provider}'. Set base_url "
            "(ONEKEY_BASE_URL or --base-url) to an OpenAI-compatible endpoint."
        )
    if creds.protocol == "anthropic":
        inner = AnthropicClient(keys, creds.model, creds.base_url, timeout, sleep, cache)
    else:
        inner = OpenAICompatClient(keys, creds.model, creds.base_url, timeout, sleep)
    return AdaptiveClient(inner, tool_mode, on_switch)


def describe_endpoint(creds) -> str:
    return creds.base_url or "(unknown - set base_url)"
