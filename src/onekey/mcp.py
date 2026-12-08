"""Minimal MCP (Model Context Protocol) client over stdio, so external tool servers can extend the agent."""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
from typing import Dict, List, Optional

from . import __version__
from .tools import ToolError, clean_env

MAX_OUTPUT = 8000


class MCPError(Exception):
    pass


class MCPServer:
    def __init__(self, name: str, command: List[str], env: Optional[dict] = None, cwd=None, timeout: float = 30):
        self.name, self.command, self.timeout = name, list(command), timeout
        self.env = dict(clean_env(), **{str(k): str(v) for k, v in (env or {}).items()})
        self.cwd = cwd
        self.proc = None
        self.inbox: "queue.Queue" = queue.Queue()
        self.next_id = 0
        self.tools: List[dict] = []

    # -- lifecycle -----------------------------------------------------------
    def start(self):
        try:
            self.proc = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                         env=self.env, cwd=self.cwd, text=True, bufsize=1)
        except (OSError, ValueError) as exc:
            raise MCPError(f"could not start '{self.name}': {exc}")
        threading.Thread(target=self._reader, daemon=True).start()
        try:
            self.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                        "clientInfo": {"name": "onekey", "version": __version__}})
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self.tools = self.request("tools/list", {}).get("tools", [])
        except MCPError:
            self.close()
            raise
        return self

    def close(self):
        proc = self.proc
        if not proc:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except (OSError, subprocess.SubprocessError):
                proc.kill()
                proc.wait()
        for pipe in (proc.stdin, proc.stdout):
            try:
                pipe.close()
            except (OSError, ValueError):
                pass
        self.proc = None

    def _reader(self):
        proc = self.proc
        try:
            for line in proc.stdout:
                line = line.strip()
                if line.startswith("{"):
                    try:
                        self.inbox.put(json.loads(line))
                    except ValueError:
                        pass
        except (OSError, ValueError):
            pass
        self.inbox.put(None)

    def _send(self, obj):
        try:
            self.proc.stdin.write(json.dumps(obj) + "\n")
            self.proc.stdin.flush()
        except (OSError, ValueError):
            raise MCPError(f"'{self.name}' is not running")

    def request(self, method, params):
        self.next_id += 1
        rid = self.next_id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        while True:
            try:
                msg = self.inbox.get(timeout=self.timeout)
            except queue.Empty:
                raise MCPError(f"'{self.name}' did not answer {method} within {self.timeout:.0f}s")
            if msg is None:
                raise MCPError(f"'{self.name}' exited")
            if msg.get("id") == rid:
                if "error" in msg:
                    raise MCPError(str(msg["error"].get("message", msg["error"])))
                return msg.get("result", {})

    def call(self, tool: str, arguments: dict) -> str:
        result = self.request("tools/call", {"name": tool, "arguments": arguments})
        parts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
        text = "\n".join(parts) or json.dumps(result.get("structuredContent", "")) or "(no output)"
        if len(text) > MAX_OUTPUT:
            text = text[:MAX_OUTPUT] + "\n...[output trimmed]"
        if result.get("isError"):
            raise ToolError(text)
        return text


def _safe(part: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", part)


def register_servers(sandbox, servers: Dict[str, dict], warn=lambda m: None) -> List[MCPServer]:
    """Start configured servers and expose their tools as mcp__<server>__<tool>."""
    started = []
    for name, spec in (servers or {}).items():
        command = spec.get("command") if isinstance(spec, dict) else None
        if isinstance(command, str):
            command = command.split()
        if not command:
            warn(f"mcp server '{name}' has no command")
            continue
        try:
            server = MCPServer(name, command, spec.get("env"), spec.get("cwd"), float(spec.get("timeout", 30))).start()
        except MCPError as exc:
            warn(str(exc))
            continue
        started.append(server)
        for tool in server.tools:
            full = f"mcp__{_safe(name)}__{_safe(tool.get('name', ''))}"[:64]
            schema = tool.get("inputSchema") or {"type": "object", "properties": {}}
            if schema.get("type") != "object":
                schema = {"type": "object", "properties": {}}

            def make(server=server, tool_name=tool.get("name", "")):
                def run(**kw):
                    sandbox._allow("mcp", f"{server.name}.{tool_name}")
                    try:
                        return server.call(tool_name, kw)
                    except MCPError as exc:
                        raise ToolError(str(exc))
                return run
            sandbox.register({"name": full, "description": (tool.get("description") or f"{name} tool")[:400], "parameters": schema},
                             make(), "mcp")
    return started
