"""Command line interface."""

from __future__ import annotations

import argparse
import atexit
import dataclasses
import getpass
import hashlib
import json
import os
import platform
import shlex
import subprocess
import sys
import time
from pathlib import Path

from . import (__version__, agents as agent_defs, analysis, claude_harness, commands, config, cwai, engine, goose_harness, harness, instructions,
               jobs, learning, llm, mcp, memory as memory_mod, providers, tasks)
from .agent import Agent
from .learning import Learner
from .skills import SkillBook
from .store import Store
from .tools import Sandbox
from .ui import UI

EXIT_USAGE = 2
LAST: dict = {}          # outcome of the most recent task (read by background jobs)
MODES = ("auto", "ask", "readonly")
SLASH = ["help", "agent", "plan", "build", "mode", "model", "models", "undo", "diff", "compact", "init", "memory", "remember",
         "forget", "skills", "learn", "sessions", "resume", "search", "status", "files", "clear", "analyze", "preplan", "bg", "jobs",
         "logs", "backend", "harness", "tui", "exit"]


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _ui(args=None) -> UI:
    return UI(color=False if args is not None and getattr(args, "no_color", False) else None)


def _workdir(path: str) -> str:
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_dir():
        raise engine.EngineError(f"Not a directory: {resolved}")
    return str(resolved)


def _approver(ui: UI):
    def approve(kind, detail):
        label = {"write": "write", "run": "run command", "mcp": "use external tool"}.get(kind, kind)
        return ui.choose(f"Allow {label}: {detail[:200]}")
    return approve


def _short_path(path: str) -> str:
    home = str(Path.home())
    return path.replace(home, "~", 1) if path.startswith(home) else path


def _undo_file(root: str) -> Path:
    return config.data_dir() / "undo" / (hashlib.sha1(root.encode()).hexdigest()[:12] + ".json")


def _save_undo(sandbox: Sandbox) -> None:
    path = _undo_file(str(sandbox.root))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sandbox.dump_journal()), encoding="utf-8")
    os.chmod(path, 0o600)


def _load_undo(sandbox: Sandbox) -> None:
    try:
        sandbox.load_journal(json.loads(_undo_file(str(sandbox.root)).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass


def _summary(ui: UI, result, started: float, undo_hint: bool = True) -> None:
    secs = time.time() - started
    if result.interrupted:
        ui.warn("stopped by you")
    elif result.finished:
        ui.good("finished")
    else:
        ui.warn(result.reason or "did not finish")
    lines = []
    if result.summary.strip():
        lines += [(result.summary.strip(), None), ("", None)]
    lines.append((f"Files changed  {', '.join(result.changed) if result.changed else 'none'}", "dim"))
    if result.steps or result.commands:
        lines.append((f"Commands run   {result.commands}    Steps {result.steps}    {secs:.0f}s", "dim"))
    else:
        lines.append((f"Took           {secs:.0f}s", "dim"))
    cached = f" ({result.cached_tokens} cached)" if result.cached_tokens else ""
    if result.input_tokens or result.output_tokens:
        lines.append((f"Tokens         {result.input_tokens} in{cached} / {result.output_tokens} out", "dim"))
    for item in result.learned:
        lines.append((f"{ui.sym['star']} learned  {item}", "magenta"))
    ui.panel("result", lines, "green" if result.finished else "yellow")
    if result.changed and undo_hint:
        ui.info("  /undo reverts these changes, /diff shows them")


# --------------------------------------------------------------------------
# a working session: model, tools, memory, skills, agent
# --------------------------------------------------------------------------

class Session:
    def __init__(self, args, ui: UI):
        self.args, self.ui = args, ui
        self.cfg = config.load()
        self.workdir = _workdir(args.dir)
        self.root = memory_mod.find_root(self.workdir)
        self.tool_mode = args.tool_mode or self.cfg.get("tool_mode") or "auto"
        self.stream = not args.no_stream and bool(self.cfg.get("stream", True))
        self.creds = providers.resolve(self.cfg, provider_override=args.provider, model_override=args.model,
                                       base_url_override=args.base_url, context_override=args.context)
        self.client = self._make_client()
        if self.creds.needs_model:
            self._discover_model()

        self.store = Store()
        self.memory = memory_mod.Memory(self.workdir)
        self.book = SkillBook(self.workdir, self.store)
        self.agents = agent_defs.load_agents(self.workdir)
        self.commands = commands.load_commands(self.workdir)
        name = args.agent or "build"
        if name not in self.agents or self.agents[name].mode != "primary":
            raise engine.EngineError(f"Unknown agent '{name}'. Available: " + ", ".join(a.name for a in self.agents.values() if a.mode == "primary"))
        defn = self.agents[name]

        self.explicit_mode = args.mode or self.cfg.get("mode")
        mode = "readonly" if defn.readonly else (self.explicit_mode or "auto")
        self.headless = bool(getattr(args, "headless", False))
        self.sandbox = Sandbox(self.workdir, mode=mode, approver=(lambda k, d: "no") if self.headless else _approver(ui),
                               rules=self.cfg.get("permissions") or [])
        instr_text, loaded = instructions.load(self.workdir)
        self.sandbox.read_hook = lambda path: instructions.nested_for(path, self.root, loaded)
        _load_undo(self.sandbox)
        self.mcp_servers = mcp.register_servers(self.sandbox, self.cfg.get("mcp"), warn=ui.warn)
        atexit.register(lambda: [s.close() for s in self.mcp_servers])

        learn = args.learn or self.cfg.get("learn") or "auto"
        self.learner = Learner(learn, self.memory, self.book, ui)
        self.info = analysis.scan_project(self.workdir)
        self.sid, resumed = self._open_session()
        self.agent = Agent(self.client, self.sandbox, ui, agent_def=defn, max_steps=args.max_steps or 40, os_name=platform.system() or "unix",
                           memory=self.memory, skillbook=self.book, store=self.store, session_id=self.sid, instruction_text=instr_text,
                           context_window=self.creds.context, compact_at=float(self.cfg.get("compact_at") or 0.5), stream=self.stream,
                           agents=self.agents, learner=self.learner)
        if resumed:
            self.agent.messages = resumed
        self.backend_choice = getattr(args, "backend", "builtin") or "builtin"
        self.max_steps_fixed = bool(args.max_steps)
        self.use_preplan = getattr(args, "preplan", False)
        self.assume_yes = getattr(args, "yes", False)

    # -- model ---------------------------------------------------------------------------
    def _make_client(self):
        return llm.make_client(self.creds, tool_mode=self.tool_mode,
                               on_switch=lambda: self.ui.warn("this model has no native tool support: using text-based tools"))

    def _discover_model(self):
        try:
            names = self.client.list_models()
        except llm.LLMError as exc:
            raise llm.LLMError(f"could not list models from {self.creds.base_url} ({exc}). Is the server running? "
                               "Pass --model to name one explicitly.")
        if not names:
            raise llm.LLMError(f"no models found on {self.creds.base_url}. Pull or load one first (for Ollama: ollama pull qwen2.5-coder).")
        pick = next((n for n in names if "coder" in n.lower()), names[0])
        self.ui.info(f"using local model {pick} (choose another with --model; available: {', '.join(names[:6])})")
        self.creds = dataclasses.replace(self.creds, model=pick)
        self.client = self._make_client()

    def switch_model(self, spec: str):
        creds = providers.resolve(self.cfg, provider_override=self.args.provider if "/" not in spec else None, model_override=spec,
                                  base_url_override=self.args.base_url, context_override=self.args.context)
        self.creds = creds
        self.client = self._make_client()
        if creds.needs_model:
            self._discover_model()
        self.agent.client = self.client
        self.agent.context_window = self.creds.context

    def _open_session(self):
        a = self.args
        sid = None
        if getattr(a, "resume", None):
            sid = int(a.resume)
        elif getattr(a, "cont", False):
            sid = self.store.last_session(self.workdir)
        if sid:
            messages = self.store.load_messages(sid)
            if messages:
                self.ui.info(f"resumed session {sid} ({len(messages)} messages)")
                return sid, messages
        return self.store.new_session(self.workdir, self.creds.provider, self.creds.model), None

    # -- running tasks -----------------------------------------------------------------------
    @property
    def mode(self) -> str:
        return self.sandbox.mode

    def banner(self):
        ui, c = self.ui, self.creds
        n_mem = sum(len(self.memory.read(s)) for s in ("user", "global", "project"))
        n_skills = len(self.book.discover())
        ui.panel(f"{ui.sym['mark']} onekey {__version__}", [
            (f"{c.provider} {ui.sym['dot']} {c.model}" + ("  (local)" if c.local else ""), "bold"),
            (_short_path(self.workdir), None),
            (f"agent: {self.agent.defn.name}   mode: {self.mode}   learn: {self.learner.mode}", "dim"),
            (f"{n_mem} memories {ui.sym['dot']} {n_skills} skills {ui.sym['dot']} {len(self.mcp_servers)} mcp   {self.info.one_line()}", "dim"),
        ])

    def task(self, text: str, *, read_only_hint=None, compact=False, show=True, analyze_text=None, agent_name=None) -> int:
        ui = self.ui
        previous = None
        if agent_name and agent_name != self.agent.defn.name and agent_name in self.agents:
            previous = (self.agent.defn, self.sandbox.mode)
            self.agent.set_agent(self.agents[agent_name])
        try:
            return self._task(text, read_only_hint, compact, show, analyze_text)
        finally:
            if previous:
                self.sandbox.mode = previous[1]
                self.agent.set_agent(previous[0])

    def _task(self, text, read_only_hint, compact, show, analyze_text) -> int:
        ui = self.ui
        a = analysis.analyze_task(analyze_text or text, self.info, read_only_hint)
        readonly_agent = self.agent.defn.readonly
        if not self.explicit_mode and not readonly_agent:
            self.sandbox.mode = a.suggested_mode
        mode = self.sandbox.mode
        if self.use_preplan:
            with ui.spinner("planning"):
                analysis.ai_plan(self.client, text, self.info, a)
        if show:
            if compact and not a.plan_summary:
                ui.info(f"  {a.one_line()}")
            else:
                analysis.render(ui, text, self.info, a, self.workdir, mode)
        if a.risk == "high" and not self.assume_yes and mode != "readonly" and ui.tty and not self.headless:
            if not ui.confirm("This looks risky. Continue?", default=False):
                ui.warn("cancelled")
                return 1
        if not self.max_steps_fixed:
            self.agent.max_steps = a.max_steps
        started = time.time()
        result = self.agent.run(f"{a.context_block()}\n\nTask: {text}", display_task=text)
        _save_undo(self.sandbox)
        _summary(ui, result, started)
        LAST.update(finished=result.finished, summary=result.summary, changed=list(result.changed), steps=result.steps,
                    commands=result.commands, learned=list(result.learned), session_id="")
        return 0 if result.finished else 1

    def undo(self) -> int:
        done = self.sandbox.undo()
        if not done:
            self.ui.warn("nothing to undo")
            return 1
        for line in done:
            self.ui.good(line)
        self.agent.note_undo(done)
        _save_undo(self.sandbox)
        return 0


def _dry_run(sess: Session, text: str, read_only_hint=None, analyze_text=None) -> int:
    ui, c = sess.ui, sess.creds
    a = analysis.analyze_task(analyze_text or text, sess.info, read_only_hint)
    analysis.render(ui, text, sess.info, a, sess.workdir, sess.sandbox.mode if sess.explicit_mode or sess.agent.defn.readonly else a.suggested_mode)
    ui.p(f"provider {c.provider}, model {c.model}, key {config.mask(c.api_key) if c.api_key else 'not needed'} (from {c.source})")
    ui.p(f"endpoint {c.base_url}   context {c.context} tokens   tools: {sess.tool_mode}   stream: {sess.stream}")
    ui.p(f"agent {sess.agent.defn.name}; learn {sess.learner.mode}; working directory {sess.workdir}")
    ui.p("(dry run: nothing was sent)")
    return 0


# --------------------------------------------------------------------------
# other terminal agents (optional delegation)
# --------------------------------------------------------------------------

def _with_model(creds, ui: UI = None):
    """Local servers may not name a model: ask the server what it has (prefers a 'coder' model)."""
    if creds is None or creds.model or not creds.needs_model:
        return creds
    try:
        names = llm.make_client(creds).list_models()
    except llm.LLMError as exc:
        raise llm.LLMError(f"could not list models from {creds.base_url} ({exc}). Is the server running? Pass --model to name one.")
    if not names:
        raise llm.LLMError(f"no models found on {creds.base_url}. Pull or load one first (for Ollama: ollama pull qwen2.5-coder).")
    pick = next((n for n in names if "coder" in n.lower()), names[0])
    if ui:
        ui.info(f"using local model {pick} (choose another with --model; available: {', '.join(names[:6])})")
    return dataclasses.replace(creds, model=pick)


def _backend_infos(cfg, args):
    try:
        c = providers.resolve(cfg, provider_override=getattr(args, "provider", None), model_override=getattr(args, "model", None),
                              base_url_override=getattr(args, "base_url", None), context_override=getattr(args, "context", None))
        builtin = (True, f"{c.provider}/{c.model or 'auto'}")
    except providers.KeyResolutionError:
        builtin = (False, "needs a key: onekey setup")
    return harness.status(cfg, builtin)


def _external(args, prompt: str, ui: UI, name=None, analyze_text=None, read_only=None) -> int:
    """Run another agent CLI (opencode, hermes, a generic engine, or a custom backend) as part of the harness:
    onekey memory goes in, output is captured, changes are detected through git, the result is recorded and learned from."""
    name = name or args.backend
    cfg = config.load()
    custom = harness.custom_specs(cfg)
    try:
        creds = providers.resolve(cfg, provider_override=args.provider, model_override=args.model,
                                  base_url_override=args.base_url, context_override=args.context)
    except providers.KeyResolutionError:
        if name == "engine":
            raise
        creds = None                                   # these tools can have their own login
    workdir = _workdir(args.dir)
    headless = bool(getattr(args, "headless", False))
    task_text = analyze_text or prompt
    a = analysis.analyze_task(task_text, analysis.scan_project(workdir), read_only)
    mode = args.mode or cfg.get("mode") or a.suggested_mode
    readonly = args.agent == "plan" or mode == "readonly"

    mem = memory_mod.Memory(workdir)
    store = Store()
    book = SkillBook(workdir, store)
    prefix = harness.context_prefix(mem.render(), book.discover())
    body = prompt
    if readonly and name not in ("opencode",):
        body = "This is a read-only task: do NOT modify, create or delete any files.\n\n" + prompt
    final = (prefix + "\n\n" + body) if prefix else body

    if name == "engine":
        cmd = engine.build_command(engine.resolve_engine(cfg), creds, final, extra_args=cfg.get("extra_args") or [])
        env_extra = cfg.get("engine_env")
    elif name in custom:
        cmd = harness.build_custom_command(name, custom[name], final, creds.provider if creds else "", creds.model if creds else "", workdir)
        env_extra = custom[name].get("env")
    elif name == "goose":
        exe = goose_harness.find_goose()
        if not exe:
            raise engine.EngineError("goose is not installed or not on PATH. Install it: onekey harness install goose   "
                                     "(or clone and build it: onekey goose install --clone --build)")
        if mode == "ask":
            raise engine.EngineError("goose cannot use onekey's ask mode (its approval prompts need its own terminal UI). "
                                     "Use --mode auto or --mode readonly, or run `goose session` directly.")
        creds = _with_model(creds, ui) if creds is not None and creds.local else creds
        cmd = goose_harness.build_command(exe, final, creds, builtins=cfg.get("goose_builtins") or ("developer",),
                                          max_turns=getattr(args, "max_turns", None) or getattr(args, "max_steps", None))
        env_extra = goose_harness.build_env(creds, "auto")
    else:
        exe = engine.find_external(name)
        if not exe:
            raise engine.EngineError(f"'{name}' is not installed or not on PATH. Install hints: onekey harness install {name}")
        cmd = engine.build_external_command(name, exe, creds, final, readonly=readonly, unattended=headless and mode == "auto")
        env_extra = None

    if args.dry_run:
        shown = [f"{body}  <+{len(prefix)} chars of memory context>" if (part == final and prefix) else part for part in cmd]
        ui.p(engine.display(shown, creds, config.mask(creds.api_key if creds else "")))
        ui.p(f"(working directory: {workdir})")
        store.close()
        return 0

    ui.panel(f"{ui.sym['mark']} onekey {__version__}", [
        (f"{name} backend", "bold"), (_short_path(workdir), None),
        (f"mode: {mode}{' (read-only)' if readonly else ''}   memory+skills added: {bool(prefix)}", "dim")])
    before = harness.git_paths(workdir)
    env = engine.build_env(os.environ, creds, env_extra)
    started = time.time()
    rc, tail = engine.run_capture(cmd, env, workdir, on_line=ui.p, timeout=args.timeout)
    changed = sorted(harness.git_paths(workdir) - before)
    if readonly and changed and name != "opencode":
        ui.warn(f"{name} was asked to stay read-only but changed: {', '.join(changed)[:160]}. Review it with git diff.")
    summary = "\n".join(tail[-25:]).strip()[-1500:]
    from .agent import RunResult
    result = RunResult(finished=rc == 0, interrupted=rc == 130, reason=f"{name} exited with code {rc}", summary=summary, changed=changed)
    messages = [{"role": "user", "text": task_text}, {"role": "assistant", "text": summary, "tool_calls": []}]
    learn = getattr(args, "learn", None) or cfg.get("learn") or "auto"
    if rc == 0 and learn != "off" and changed and creds is not None and not readonly:
        try:
            client = llm.make_client(creds)
            with ui.spinner("reflecting"):
                result.learned = learning.reflect(client, Learner(learn, mem, book, ui), messages, learning.MIN_TOOL_CALLS, True)
        except (llm.LLMError, providers.KeyResolutionError):
            pass
    sid = store.new_session(workdir, name, creds.model if creds else "", task_text[:70])
    store.save_messages(sid, messages, task_text[:70])
    store.index(sid, "user", task_text)
    if summary:
        store.index(sid, "assistant", summary[-600:])
    store.close()
    _summary(ui, result, started, undo_hint=False)
    LAST.update(finished=result.finished, summary=summary, changed=list(changed), steps=0, commands=0,
                learned=list(result.learned), session_id="")
    return rc


def _run_backend(name, args, text, ui, *, analyze_text=None, ro=None, guard=False) -> int:
    """Run one task on one named backend."""
    if name == "claude":
        return _run_claude(args, tasks.with_guard(text) if guard else text, ui, analyze_text=analyze_text or text, read_only_hint=ro)
    if name == "builtin":
        sess = Session(args, ui)
        if args.dry_run:
            return _dry_run(sess, text, ro, analyze_text)
        sess.banner()
        return sess.task(text, read_only_hint=ro, analyze_text=analyze_text)
    prompt = tasks.with_guard(text) if (guard and name == "engine") else text
    return _external(args, prompt, ui, name, analyze_text=analyze_text or text, read_only=ro)


def _resolve_backends(args, text, ui, analyze_text=None, ro=None):
    """--backend NAME | a,b,c (fallback chain) | auto (routed by task and availability) -> ordered names."""
    cfg = config.load()
    names = harness.parse_backend_arg(getattr(args, "backend", "builtin"), cfg)
    if names == ["auto"]:
        a = analysis.analyze_task(analyze_text or text, analysis.scan_project(_workdir(args.dir)), ro)
        names = harness.route(analyze_text or text, a.category, a.complexity, cfg, _backend_infos(cfg, args))
        ui.info(f"  auto-routing: {' > '.join(names)}")
    return names


def _run_chain(args, names, text, ui, **kw) -> int:
    """Try the backends in order; move on when one is unavailable or does not finish."""
    if len(names) == 1:
        return _run_backend(names[0], args, text, ui, **kw)
    if args.dry_run:
        ui.p(f"backend order: {' > '.join(names)}  (dry run shows the first)")
        return _run_backend(names[0], args, text, ui, **kw)
    last = 1
    for i, name in enumerate(names):
        more = i < len(names) - 1
        try:
            rc = _run_backend(name, args, text, ui, **kw)
        except (engine.EngineError, claude_harness.HarnessError, providers.KeyResolutionError, llm.LLMError) as exc:
            if not more:
                raise
            ui.warn(f"{name} could not run ({exc}); trying {names[i + 1]}")
            continue
        if rc == 0 or rc == 130 or not more:
            return rc
        ui.warn(f"{name} did not finish; trying {names[i + 1]}")
        last = rc
    return last


# --------------------------------------------------------------------------
# Claude Code harness
# --------------------------------------------------------------------------

def _run_claude(args, prompt: str, ui: UI, analyze_text=None, read_only_hint=None) -> int:
    cfg = config.load()
    exe = claude_harness.find_claude()
    if not exe:
        raise engine.EngineError("Claude Code (`claude`) is not installed or not on PATH. "
                                 "Install it: https://docs.claude.com/en/docs/claude-code/overview  (or set ONEKEY_CLAUDE_BIN)")
    workdir = _workdir(args.dir)
    headless = bool(getattr(args, "headless", False))
    info = analysis.scan_project(workdir)
    a = analysis.analyze_task(analyze_text or prompt, info, read_only_hint)
    readonly_agent = args.agent == "plan"
    mode = "readonly" if readonly_agent else (args.mode or cfg.get("mode") or a.suggested_mode)
    perm, allowed, disallowed = claude_harness.map_permissions(mode, cfg.get("permissions") or [], getattr(args, "claude_permission", None),
                                                               readonly_agent)
    mem = memory_mod.Memory(workdir)
    store = Store()
    book = SkillBook(workdir, store)
    append = claude_harness.context_block(mem.render(), book.discover())
    model = None
    if args.model:
        head, _, rest = args.model.partition("/")
        model = rest if head == "anthropic" and rest else args.model
    api_key = ""
    try:
        creds = providers.resolve(cfg, provider_override=args.provider or "anthropic", model_override=None, base_url_override=None)
        api_key = creds.api_key
    except providers.KeyResolutionError:
        creds = None                       # fine: Claude Code can use its own login
    version = claude_harness.get_version(exe)
    cmd = claude_harness.build_command(exe, prompt, model=model, permission_mode=perm, allowed=allowed, disallowed=disallowed,
                                       max_turns=getattr(args, "max_turns", None) or getattr(args, "max_steps", None),
                                       max_budget=getattr(args, "max_budget_usd", None), append_system=append,
                                       continue_=getattr(args, "cont", False), unattended=headless, version=version)
    if args.dry_run:
        analysis.render(ui, prompt, info, a, workdir, f"claude:{perm}")
        shown = ["<append-system-prompt: %d chars>" % len(append) if part == append and append else part for part in cmd]
        ui.p(" ".join(__import__("shlex").quote(x) for x in shown))
        ui.p(f"claude {'.'.join(map(str, version)) if version else '(version unknown)'}; working directory {workdir}; "
             f"api key {'passed' if api_key else 'not passed (Claude Code uses its own login)'}")
        ui.p("(dry run: nothing was sent)")
        return 0
    ui.panel(f"{ui.sym['mark']} onekey {__version__}", [
        ("claude code harness" + (f" {'.'.join(map(str, version))}" if version else ""), "bold"),
        (_short_path(workdir), None),
        (f"permission mode: {perm}   memory+skills injected: {bool(append)}", "dim"),
    ])
    analysis.render(ui, prompt, info, a, workdir, f"claude:{perm}")
    if a.risk == "high" and not getattr(args, "yes", False) and mode != "readonly" and ui.tty and not headless:
        if not ui.confirm("This looks risky. Continue?", default=False):
            ui.warn("cancelled")
            return 1
    env = claude_harness.harness_env(os.environ, api_key)
    started = time.time()
    res = claude_harness.run_stream(cmd, env, workdir, ui, analyze_text or prompt, timeout=getattr(args, "timeout", None))
    from .agent import RunResult
    result = RunResult(finished=res.finished, interrupted=res.interrupted, reason=res.summary if not res.finished else "", steps=res.steps,
                       summary=res.summary, changed=res.changed, commands=res.commands)
    learn = getattr(args, "learn", None) or cfg.get("learn") or "auto"
    sid = store.new_session(workdir, "claude-code", model or "default", (analyze_text or prompt)[:70])
    if res.finished and learn != "off" and perm != "plan" and creds is not None and creds.provider == "anthropic":
        try:
            client = llm.make_client(creds)
            learner = Learner(learn, mem, book, ui)
            from . import learning
            with ui.spinner("reflecting"):
                result.learned = learning.reflect(client, learner, res.messages, res.steps, True)
        except (llm.LLMError, providers.KeyResolutionError):
            pass
    store.save_messages(sid, [m for m in res.messages if m["role"] != "tool" or m.get("results")], (analyze_text or prompt)[:70])
    store.index(sid, "user", analyze_text or prompt)
    if res.summary.strip():
        store.index(sid, "assistant", res.summary)
    store.close()
    _summary(ui, result, started, undo_hint=False)
    if res.cost_usd is not None or res.session_id:
        ui.info(f"  claude code: {res.turns} turns, ${res.cost_usd:.4f}" if res.cost_usd is not None else "  claude code finished")
        if res.session_id:
            ui.info(f"  continue it in Claude Code with: claude --resume {res.session_id}")
    LAST.update(finished=res.finished, summary=res.summary, changed=list(res.changed), steps=res.steps, commands=res.commands,
                learned=list(result.learned), session_id=res.session_id)
    return 0 if res.finished else 1


# --------------------------------------------------------------------------
# slash commands in the interactive shell
# --------------------------------------------------------------------------

HELP = [
    "/agent [name]     switch agent (build, plan, explore..., custom)    /plan  /build   shortcuts",
    "/mode <m>         auto | ask | readonly",
    "/model [spec]     show or switch model, e.g. ollama/qwen2.5-coder    /models  list models",
    "/undo  /diff      revert or show the last task's file changes",
    "/compact          compress the conversation now",
    "/init             write AGENTS.md for this project",
    "/memory           show what is remembered    /remember <fact>   /forget <text>",
    "/skills           list skills and their usage",
    "/learn <m>        auto | ask | off  (self-learning)",
    "/sessions  /resume <id>  /search <words>   past sessions and recall",
    "/analyze <task>   analyze without running      /preplan <task>   plan first, then run",
    "/bg [--worktree] <task>   run a task in the background    /jobs   /logs <id>",
    "/backend [name]   send tasks to another agent: claude, opencode, hermes, auto, a,b (fallback)    /harness   list them",
    "/tui [chat|editor|ai-only]   open the bundled Code With AI terminal UI with your key (returns here when you leave it)",
    "/status  /files  /clear  /exit",
    "custom commands live in .onekey/commands/*.md",
]


def _slash(sess: Session, line: str) -> bool:
    """Handle one /command. Returns True to leave the shell."""
    ui, agent = sess.ui, sess.agent
    cmd, _, rest = line[1:].partition(" ")
    rest = rest.strip()
    if cmd in ("exit", "quit", "q"):
        return True
    if cmd == "help":
        custom = [f"/{c.name:<14} {c.description}" for c in sess.commands.values()]
        ui.panel("commands", HELP + ([""] + custom if custom else []))
    elif cmd in ("agent", "plan", "build"):
        name = {"plan": "plan", "build": "build"}.get(cmd, rest)
        if not name:
            ui.p("agents: " + ", ".join(f"{a.name}{'*' if a.name == agent.defn.name else ''}" for a in sess.agents.values() if a.mode == "primary"))
        elif name in sess.agents and sess.agents[name].mode == "primary":
            if not sess.agents[name].readonly:
                sess.sandbox.mode = sess.explicit_mode or "auto"
            agent.set_agent(sess.agents[name])
            ui.good(f"agent: {name}   mode: {sess.sandbox.mode}")
            if cmd == "plan" and rest:
                sess.task(rest, compact=True)
        else:
            ui.warn(f"unknown agent '{name}'")
    elif cmd == "mode":
        if rest in MODES:
            sess.explicit_mode, sess.sandbox.mode = rest, rest
            ui.good(f"mode: {rest}")
        else:
            ui.warn("usage: /mode auto|ask|readonly")
    elif cmd == "model":
        if rest:
            try:
                sess.switch_model(rest)
                ui.good(f"model: {sess.creds.provider}/{sess.creds.model}")
            except (providers.KeyResolutionError, llm.LLMError, engine.EngineError) as exc:
                ui.error(str(exc))
        else:
            ui.p(f"{sess.creds.provider}/{sess.creds.model}   context {sess.creds.context}   tools: {'text' if sess.client.prompt_mode else 'native'}")
    elif cmd == "models":
        try:
            ui.p("\n".join(sess.client.list_models()) or "(none)")
        except llm.LLMError as exc:
            ui.error(str(exc))
    elif cmd == "undo":
        sess.undo()
    elif cmd == "diff":
        ui.diff(sess.sandbox.diff_all(), limit=80) if sess.sandbox.diff_all() else ui.warn("no changes to show")
    elif cmd == "compact":
        ui.good("compacted") if agent.compact(force=True) else ui.warn("nothing to compact yet")
    elif cmd == "init":
        sess.task(instructions.INIT_PROMPT, compact=True, show=False, analyze_text="write documentation AGENTS.md", agent_name="build")
    elif cmd == "memory":
        text = sess.memory.render()
        ui.p(text or "nothing remembered yet")
    elif cmd == "remember":
        try:
            ui.good(sess.memory.add("user", rest))
            agent.rebuild_system()
        except ValueError as exc:
            ui.warn(str(exc))
    elif cmd == "forget":
        for scope in ("user", "global", "project"):
            try:
                ui.good(sess.memory.remove(scope, rest))
                agent.rebuild_system()
                break
            except ValueError:
                continue
        else:
            ui.warn("no single matching entry")
    elif cmd == "skills":
        _print_skills(ui, sess.book)
    elif cmd == "learn":
        if rest in ("auto", "ask", "off"):
            sess.learner.mode = rest
            agent.rebuild_system()
            ui.good(f"learn: {rest}")
        else:
            ui.warn("usage: /learn auto|ask|off")
    elif cmd == "sessions":
        _print_sessions(ui, sess.store, sess.workdir)
    elif cmd == "resume":
        try:
            sid = int(rest) if rest else sess.store.last_session(sess.workdir)
            messages = sess.store.load_messages(sid) if sid else []
        except ValueError:
            messages = []
        if messages:
            agent.messages, agent.sid = messages, sid
            ui.good(f"resumed session {sid} ({len(messages)} messages)")
        else:
            ui.warn("no such session")
    elif cmd == "search":
        _print_hits(ui, sess.store.search(rest))
    elif cmd == "status":
        sess.info = analysis.scan_project(sess.workdir)
        sess.banner()
    elif cmd == "files":
        ui.p(sess.sandbox.list_dir("."))
    elif cmd == "clear":
        agent.messages.clear()
        agent.sid = sess.store.new_session(sess.workdir, sess.creds.provider, sess.creds.model)
        ui.good("conversation cleared")
    elif cmd == "analyze":
        a = analysis.analyze_task(rest or "?", sess.info)
        analysis.render(ui, rest, sess.info, a, sess.workdir, sess.sandbox.mode)
    elif cmd == "preplan":
        if rest:
            previous, sess.use_preplan = sess.use_preplan, True
            try:
                sess.task(rest)
            finally:
                sess.use_preplan = previous
        else:
            ui.warn("usage: /preplan <task>")
    elif cmd == "backend":
        if not rest:
            ui.p(f"backend: {sess.backend_choice}   (choices: {', '.join(harness.all_names(sess.cfg) + ['auto'])}, or a fallback chain like claude,builtin)")
        else:
            try:
                harness.parse_backend_arg(rest, sess.cfg)
                sess.backend_choice = rest
                ui.good(f"backend: {rest}" + ("" if rest == "builtin" else "   (plain messages now go there; /backend builtin returns)"))
            except harness.HarnessError as exc:
                ui.warn(str(exc))
    elif cmd == "harness":
        _print_harness(ui, _backend_infos(sess.cfg, sess.args), sess.cfg)
    elif cmd == "tui":
        ns = argparse.Namespace(**{k: v for k, v in vars(sess.args).items() if k != "func"})
        ns.start, ns.script, ns.install_deps, ns.skip_deps_check, ns.dir = (rest if rest in cwai.START_MODES else "chat"), None, False, False, sess.workdir
        try:
            _run_tui(ns, ui)
        except (engine.EngineError, llm.LLMError, providers.KeyResolutionError) as exc:
            ui.error(str(exc))
    elif cmd == "bg":
        worktree = rest.startswith("--worktree")
        task_text = rest[len("--worktree"):].strip() if worktree else rest
        if task_text:
            ns = argparse.Namespace(**{k: v for k, v in vars(sess.args).items() if k != "func"})
            ns.prompt, ns.worktree, ns.name, ns.no_notify = [task_text], worktree, "", False
            ns.dir = sess.workdir
            _submit_job(ns, task_text, ui)
        else:
            ui.warn("usage: /bg [--worktree] <task>")
    elif cmd == "jobs":
        _print_jobs(ui, jobs.JobStore().list())
    elif cmd == "logs":
        try:
            ui.p(jobs.JobStore().read_log(jobs.JobStore().find(rest).id, 40) or "(empty)")
        except jobs.JobError as exc:
            ui.warn(str(exc))
    elif cmd in sess.commands:
        c = sess.commands[cmd]
        sess.task(c.render(rest), compact=True, agent_name=c.agent)
    else:
        ui.warn(f"unknown command /{cmd} (try /help)")
    return False


def _print_skills(ui: UI, book: SkillBook) -> None:
    rows = book.report()
    if not rows:
        ui.p("no skills yet. The agent saves them after complex tasks, or add SKILL.md files under .onekey/skills/")
        return
    for r in rows:
        stale = ui.paint("  stale", "yellow") if r["stale"] else ""
        ui.p(f"  {ui.paint(r['name'].ljust(24), 'cyan')} {r['description'][:60]}")
        ui.p(f"  {' ' * 24} {ui.paint(f'{r['source']}, used {r['loads']}x, revised {r['revisions']}x, idle {r['idle_days']}d', 'dim')}{stale}")


def _print_sessions(ui: UI, store: Store, cwd=None) -> None:
    rows = store.list_sessions(15, cwd)
    if not rows:
        ui.p("no saved sessions")
    for r in rows:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["updated"]))
        ui.p(f"  {ui.paint(str(r['id']).rjust(4), 'cyan')}  {when}  {r['title'] or '(untitled)'}  {ui.paint(_short_path(r['cwd']), 'dim')}")


def _print_hits(ui: UI, hits) -> None:
    if not hits:
        ui.p("nothing found")
    for h in hits:
        ui.p(f"  {ui.paint('#' + str(h['sid']), 'cyan')} {h.get('title') or ''}  {ui.paint(h['role'], 'dim')}: {h['text'][:150]}")


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

def cmd_setup(args) -> int:
    ui = _ui(args)
    cfg = config.load()
    table = providers.all_providers(cfg)
    wanted = args.provider
    keyless = bool(wanted and wanted in table and (table[wanted].keyless or table[wanted].local))
    key = args.key or os.environ.get("ONEKEY_API_KEY")
    if not key and not keyless:
        key = getpass.getpass("Paste your API key (input is hidden): ").strip()
    if not key and not keyless:
        ui.error("no key entered. For a local model use: onekey setup --provider ollama")
        return EXIT_USAGE
    provider = wanted or (providers.detect_provider(key) if key else None)
    if not provider:
        provider = input(f"Which provider is this key for? ({', '.join(table)}) ").strip().lower()
    if not provider:
        ui.error("no provider given.")
        return EXIT_USAGE
    if cfg.get("provider") != provider:
        cfg["model"] = None
    cfg["provider"] = provider
    if args.model:
        cfg["model"] = args.model
    if args.base_url:
        cfg["base_url"] = args.base_url
    if args.engine:
        cfg["engine"] = args.engine
    cfg["api_key"] = None if (args.no_store_key or not key) else key
    path = config.save(cfg)
    info = providers.get_provider(provider, cfg)
    ui.good(f"saved {path}")
    ui.p(f"  provider  {provider}{' (local, no key needed)' if keyless else ''}")
    ui.p(f"  model     {cfg.get('model') or info.default_model or ('(auto-detected from the server)' if keyless else '(set with --model)')}")
    ui.p(f"  key       {'none' if not key else 'not stored (use ONEKEY_API_KEY)' if args.no_store_key else config.mask(key)}")
    ui.p("\nNext: `onekey doctor --ping`, then just run `onekey`.")
    return 0


def cmd_run(args) -> int:
    ui = _ui(args)
    text = " ".join(args.prompt).strip()
    if not text:
        ui.error('give the agent a task, e.g. onekey run "add input validation"')
        return EXIT_USAGE
    names = _resolve_backends(args, text, ui, analyze_text=text)
    return _run_chain(args, names, text, ui, analyze_text=text, guard=True)


def cmd_do(args) -> int:
    ui = _ui(args)
    if args.task == "scaffold" and not args.notes:
        ui.error('`scaffold` needs a description, e.g. --notes "a flask todo app"')
        return EXIT_USAGE
    text = tasks.build_prompt(args.task, args.target, args.notes)
    ro = tasks.TASKS[args.task].read_only
    short = f"{args.task.replace('-', ' ')} {args.target if args.target != '.' else ''} {args.notes or ''}".strip()
    names = _resolve_backends(args, text, ui, analyze_text=short, ro=ro)
    return _run_chain(args, names, text, ui, analyze_text=short, ro=ro, guard=False)


def cmd_init(args) -> int:
    ui = _ui(args)
    sess = Session(args, ui)
    if args.dry_run:
        return _dry_run(sess, instructions.INIT_PROMPT, analyze_text="write documentation AGENTS.md")
    sess.banner()
    return sess.task(instructions.INIT_PROMPT, analyze_text="write documentation AGENTS.md", agent_name="build")


def cmd_analyze(args) -> int:
    ui = _ui(args)
    text = " ".join(args.prompt).strip()
    if not text:
        ui.error("describe the task to analyze")
        return EXIT_USAGE
    workdir = _workdir(args.dir)
    info = analysis.scan_project(workdir)
    a = analysis.analyze_task(text, info)
    if args.preplan:
        cfg = config.load()
        creds = providers.resolve(cfg, provider_override=args.provider, model_override=args.model,
                                  base_url_override=args.base_url, context_override=args.context)
        client = llm.make_client(creds)
        with ui.spinner("planning"):
            planned = analysis.ai_plan(client, text, info, a)
        if planned is None:
            ui.warn("could not get a plan from the model; showing the local analysis only")
    analysis.render(ui, text, info, a, workdir, args.mode or a.suggested_mode)
    return 0


def cmd_shell(args) -> int:
    ui = _ui(args)
    sess = Session(args, ui)
    try:
        import readline
        hist = config.data_dir() / "history"
        try:
            readline.read_history_file(str(hist))
        except OSError:
            pass
        names = ["/" + n for n in SLASH] + ["/" + c for c in sess.commands]
        readline.set_completer(lambda text, i: ([n for n in names if n.startswith(text)] + [None])[i])
        readline.parse_and_bind("tab: complete")
        readline.set_completer_delims(" \t\n")
        atexit.register(lambda: (hist.parent.mkdir(parents=True, exist_ok=True), readline.write_history_file(str(hist))))
    except ImportError:
        pass
    sess.banner()
    ui.info("Describe a task and the agent works on it. /help for commands, Tab completes, Ctrl-C stops a running task.")
    while True:
        try:
            label = sess.agent.defn.name if sess.agent.defn.name != "build" else ""
            line = input("\n" + (ui.paint(f"[{label}] ", "magenta") if label else "") + ui.prompt_text()).strip()
        except EOFError:
            ui.p()
            return 0
        except KeyboardInterrupt:
            ui.p()
            continue
        if not line:
            continue
        try:
            if line.startswith("/"):
                if _slash(sess, line):
                    return 0
            elif sess.backend_choice != "builtin":
                ns = argparse.Namespace(**{k: v for k, v in vars(sess.args).items() if k != "func"})
                ns.backend, ns.dir, ns.prompt = sess.backend_choice, sess.workdir, [line]
                _run_chain(ns, _resolve_backends(ns, line, ui, analyze_text=line), line, ui, analyze_text=line, guard=True)
            else:
                sess.task(line, compact=True)
        except (llm.LLMError, providers.KeyResolutionError, engine.EngineError, claude_harness.HarnessError) as exc:
            _error(ui, str(exc), sess.creds)


def cmd_undo(args) -> int:
    ui = _ui(args)
    sandbox = Sandbox(_workdir(args.dir))
    _load_undo(sandbox)
    done = sandbox.undo()
    if not done:
        ui.warn("nothing to undo")
        return 1
    for line in done:
        ui.good(line)
    _save_undo(sandbox)
    return 0


def cmd_models(args) -> int:
    ui = _ui(args)
    cfg = config.load()
    if args.providers:
        for p in providers.all_providers(cfg).values():
            kind = "local " if p.local else "hosted"
            key = "no key" if p.keyless else p.key_env
            ui.p(f"  {ui.paint(p.id.ljust(11), 'cyan')} {kind}  {p.protocol.ljust(9)} {key.ljust(20)} {p.default_model or '(auto / pass --model)'}")
        return 0
    creds = providers.resolve(cfg, provider_override=args.provider, model_override=args.model,
                              base_url_override=args.base_url, context_override=args.context)
    try:
        names = llm.make_client(creds).list_models()
    except llm.LLMError as exc:
        _error(ui, str(exc), creds)
        return EXIT_USAGE
    ui.p(f"{creds.provider} at {creds.base_url}")
    ui.p("\n".join(f"  {n}" for n in names) or "  (none)")
    return 0


def cmd_memory(args) -> int:
    ui = _ui(args)
    mem = memory_mod.Memory(_workdir(args.dir))
    text = " ".join(args.text).strip()
    try:
        if args.action == "add":
            ui.good(mem.add(args.scope, text))
        elif args.action == "forget":
            for scope in ([args.scope] if args.scope_given else ["user", "global", "project"]):
                try:
                    ui.good(mem.remove(scope, text))
                    break
                except ValueError:
                    continue
            else:
                ui.warn("no single matching entry")
                return 1
        elif args.action == "clear":
            mem.clear(args.scope)
            ui.good(f"cleared {args.scope} memory")
        else:
            ui.p(mem.render() or "nothing remembered yet")
            for scope in ("user", "global", "project"):
                ui.info(f"  {scope}: {mem.path(scope)}")
    except ValueError as exc:
        ui.error(str(exc))
        return EXIT_USAGE
    return 0


def cmd_skills(args) -> int:
    ui = _ui(args)
    store = Store()
    book = SkillBook(_workdir(args.dir), store)
    try:
        if args.action == "show":
            ui.p(book.load(args.name))
        elif args.action == "archive":
            ui.good(book.archive(args.name))
        elif args.action == "review":
            stale = [r for r in book.report(args.days) if r["stale"]]
            for r in stale:
                ui.p(f"  {r['name']}  idle {r['idle_days']}d, used {r['loads']}x")
            ui.p(f"{len(stale)} stale skill(s). Archive with: onekey skills archive NAME" if stale else "no stale skills")
        else:
            _print_skills(ui, book)
    except ValueError as exc:
        ui.error(str(exc))
        return EXIT_USAGE
    finally:
        store.close()
    return 0


def cmd_sessions(args) -> int:
    store = Store()
    _print_sessions(_ui(args), store, None if args.all else _workdir(args.dir))
    store.close()
    return 0


def cmd_search(args) -> int:
    store = Store()
    _print_hits(_ui(args), store.search(" ".join(args.query)))
    store.close()
    return 0


def cmd_agents(args) -> int:
    ui = _ui(args)
    for a in agent_defs.load_agents(_workdir(args.dir)).values():
        flags = ", ".join(x for x in (a.mode, "read-only" if a.readonly else "") if x)
        ui.p(f"  {ui.paint(a.name.ljust(12), 'cyan')} {a.description}  {ui.paint('[' + flags + ']', 'dim')}")
    return 0


def cmd_mcp(args) -> int:
    ui = _ui(args)
    cfg = config.load()
    servers = dict(cfg.get("mcp") or {})
    if args.action == "add":
        if not args.name or not args.server_cmd:
            ui.error("usage: onekey mcp add NAME COMMAND [ARGS...]")
            return EXIT_USAGE
        servers[args.name] = {"command": args.server_cmd}
        cfg["mcp"] = servers
        config.save(cfg)
        ui.good(f"added mcp server '{args.name}'")
        return 0
    if args.action == "remove":
        if servers.pop(args.name, None) is None:
            ui.warn("no such server")
            return 1
        cfg["mcp"] = servers
        config.save(cfg)
        ui.good(f"removed '{args.name}'")
        return 0
    if not servers:
        ui.p("no MCP servers configured. Add one: onekey mcp add NAME COMMAND [ARGS...]")
        return 0
    sb = Sandbox(_workdir(args.dir))
    started = mcp.register_servers(sb, servers, warn=ui.warn)
    for s in started:
        ui.p(f"  {ui.paint(s.name, 'cyan')}  {len(s.tools)} tools: " + ", ".join(t.get("name", "?") for t in s.tools[:8]))
        s.close()
    return 0


def cmd_tasks(_args) -> int:
    ui = _ui()
    width = max(len(name) for name in tasks.TASKS)
    for name, task in tasks.TASKS.items():
        tag = " [read-only]" if task.read_only else ""
        ui.p(f"  {ui.paint(name.ljust(width), 'cyan')}  {task.summary}{tag}")
    ui.p('\nUsage: onekey do <task> [target] [--notes "extra instructions"]')
    return 0


def cmd_doctor(args) -> int:
    ui = _ui(args)
    ok = True
    cfg_file = config.config_path()
    ui.p(f"config file : {cfg_file} ({'found' if cfg_file.exists() else 'not created yet'})")
    ui.p(f"data folder : {config.data_dir()}" + (f"   profile: {config.profile_name()}" if config.profile_name() else ""))
    cfg = config.load()
    creds = None
    try:
        creds = providers.resolve(cfg, base_url_override=args.base_url)
        key = f"{config.mask(creds.api_key)}  (from {creds.source})" if creds.api_key else "not needed (local model)"
        ui.p(f"key         : {ui.paint('OK', 'green')}  {key}")
        ui.p(f"provider    : {creds.provider}   model: {creds.model or '(auto-detect)'}   context: {creds.context}")
        ui.p(f"endpoint    : {creds.base_url}")
    except providers.KeyResolutionError as exc:
        ok = False
        ui.p(f"key         : {ui.paint('FAIL', 'red')}  {exc}")
    if args.ping and creds:
        try:
            client = llm.make_client(creds)
            model = creds.model
            if creds.needs_model:
                names = client.list_models()
                ui.p(f"models      : {', '.join(names[:6]) or '(none)'}")
                model = next((n for n in names if "coder" in n.lower()), names[0] if names else "")
                client = llm.make_client(dataclasses.replace(creds, model=model))
            with ui.spinner("contacting the provider"):
                reply = client.chat("Reply with the single word: ok", [{"role": "user", "text": "ping"}], None)
            ui.p(f"ping        : {ui.paint('OK', 'green')}  {model} answered {reply.text.strip()[:30]!r}")
        except (llm.LLMError, IndexError) as exc:
            ok = False
            ui.p(f"ping        : {ui.paint('FAIL', 'red')}  {exc}")
    claude_exe = claude_harness.find_claude()
    if claude_exe:
        ver = claude_harness.get_version(claude_exe)
        logged = claude_harness.auth_status(claude_exe)
        login = "logged in" if logged else "not logged in (run: claude auth login)" if logged is False else "login status unknown"
        ui.p(f"claude code : found {claude_exe} {'.'.join(map(str, ver)) if ver else ''}, {login}  (use --backend claude)")
    else:
        ui.p("claude code : not installed (optional; use --backend claude once installed)")
    for name in engine.EXTERNAL:
        exe = engine.find_external(name)
        ui.p(f"{name.ljust(12)}: {'found at ' + exe + ' (use --backend ' + name + ')' if exe else 'not installed (optional)'}")
    ui.p("\nAll good." if ok else "\nFix the items marked FAIL and run `onekey doctor` again.")
    return 0 if ok else 1


def cmd_config(_args) -> int:
    cfg = config.load()
    shown = dict(cfg)
    shown["api_key"] = config.mask(cfg.get("api_key"))
    print(json.dumps(shown, indent=2))
    return 0



# --------------------------------------------------------------------------
# background jobs
# --------------------------------------------------------------------------

def _jsonable(value) -> bool:
    try:
        json.dumps(value)
        return True
    except (TypeError, ValueError):
        return False


def _submit_job(args, text: str, ui: UI):
    """Create and start a background job. Returns the Job, or None if refused."""
    if os.name != "posix":
        ui.error("background jobs need Linux, macOS or Termux")
        return None
    workdir = _workdir(args.dir)
    info = analysis.scan_project(workdir)
    a = analysis.analyze_task(text, info)
    if a.risk == "high" and not getattr(args, "yes", False) and not a.read_only:
        ui.error("this task looks risky (" + ", ".join(a.risk_flags) + "). Nobody can confirm it in the background; "
                 "re-run with --yes if you are sure, or use --worktree so it works on a separate branch.")
        return None
    store = jobs.JobStore()
    worktree = bool(getattr(args, "worktree", False))
    clash = [j for j in store.list() if j.status in jobs.ACTIVE and j.run_cwd == workdir]
    if clash and not worktree:
        ui.warn(f"job {clash[0].id} is already working in this folder; use --worktree to keep them apart")
    argd = {k: v for k, v in vars(args).items() if k != "func" and _jsonable(v)}
    argd["prompt"] = [text]
    job = store.create(text, getattr(args, "backend", "builtin") or "builtin", workdir, argd,
                       name=getattr(args, "name", "") or "", notify=not getattr(args, "no_notify", False))
    try:
        if worktree:
            job = jobs.create_worktree(store, job)
        job = jobs.spawn(store, job, dict(os.environ))
    except jobs.JobError as exc:
        store.remove(job.id)
        ui.error(str(exc))
        return None
    ui.good(f"started background job {job.id}" + (f" ({job.name})" if job.name else ""))
    ui.p(f"  task      {text[:90]}")
    ui.p(f"  backend   {job.backend}" + (f"   worktree {job.branch}" if job.worktree else ""))
    ui.p(f"  follow    onekey logs {job.id} -f      status  onekey jobs      result  onekey result {job.id}      stop  onekey stop {job.id}")
    return job


def _print_jobs(ui: UI, rows) -> None:
    if not rows:
        ui.p("no background jobs. Start one: onekey bg \"your task\"")
        return
    colour = {"done": "green", "failed": "red", "running": "cyan", "queued": "yellow", "stopped": "yellow"}
    for j in rows[:30]:
        tag = j.name or j.task
        extra = f"  [{j.branch}]" if j.branch else ""
        ui.p(f"  {ui.paint(j.id, 'bold')}  {ui.paint(j.status.ljust(8), colour.get(j.status, 'dim'))} {j.backend.ljust(8)} "
             f"{jobs.duration(j).rjust(7)}  {tag[:52]}{ui.paint(extra, 'dim')}")


def cmd_bg(args) -> int:
    ui = _ui(args)
    text = " ".join(args.prompt).strip()
    if not text:
        ui.error("give the job a task, e.g. onekey bg \"update the dependencies and run the tests\"")
        return EXIT_USAGE
    if args.dry_run:
        info = analysis.scan_project(_workdir(args.dir))
        a = analysis.analyze_task(text, info)
        analysis.render(ui, text, info, a, _workdir(args.dir), args.mode or a.suggested_mode)
        ui.p(f"backend {args.backend}; worktree {bool(args.worktree)}; (dry run: no job was started)")
        return 0
    return 0 if _submit_job(args, text, ui) else 1


def cmd_job(args) -> int:
    """Internal: the detached process that actually runs a background job."""
    store = jobs.JobStore()
    job = store.load(args.id)
    store.update(job.id, status="running", pid=os.getpid(), started=job.started or time.time())
    ns = argparse.Namespace(**job.args)
    ns.dir, ns.headless, ns.yes, ns.no_color, ns.dry_run = job.run_cwd, True, True, True, False
    ns.func = cmd_run
    print(f"[onekey job {job.id}] {job.backend} backend in {job.run_cwd}", flush=True)
    LAST.clear()
    error = ""
    try:
        rc = cmd_run(ns)
    except (config.ConfigError, providers.KeyResolutionError, engine.EngineError, llm.LLMError, claude_harness.HarnessError) as exc:
        rc, error = 2, str(exc)
        print(f"error: {exc}", flush=True)
    except Exception as exc:                      # a crash must be recorded, not lost
        import traceback
        traceback.print_exc()
        rc, error = 1, f"{type(exc).__name__}: {exc}"
    current = store.load(job.id)
    if current.status == "stopped":
        return rc
    store.update(job.id, status="done" if rc == 0 else "failed", finished=time.time(), exit_code=rc, error=error,
                 summary=str(LAST.get("summary", ""))[:4000], changed=list(LAST.get("changed", [])),
                 session_id=str(LAST.get("session_id", "")))
    try:
        jobs.finish_worktree(store, store.load(job.id))
    except jobs.JobError as exc:
        store.update(job.id, error=(error + " " if error else "") + f"worktree: {exc}")
    final = store.load(job.id)
    print(f"[onekey job {job.id}] {final.status} after {jobs.duration(final)}", flush=True)
    if final.notify:
        jobs.notify(f"onekey job {final.id} {final.status}", final.summary.strip().splitlines()[0] if final.summary.strip() else final.task)
    return rc


def cmd_jobs(args) -> int:
    ui = _ui(args)
    rows = jobs.JobStore().list()
    if args.active:
        rows = [j for j in rows if j.status in jobs.ACTIVE]
    _print_jobs(ui, rows)
    return 0


def cmd_logs(args) -> int:
    ui = _ui(args)
    store = jobs.JobStore()
    try:
        job = store.find(args.id)
        if not args.follow:
            sys.stdout.write(store.read_log(job.id, args.lines))
            return 0
        sys.stdout.write(store.read_log(job.id, args.lines))
        sys.stdout.flush()
        pos = len(store.read_log(job.id).encode("utf-8", "replace"))
        # follow from here on
        seen = pos
        while True:
            data = store.log_path(job.id).read_bytes() if store.log_path(job.id).exists() else b""
            if len(data) > seen:
                sys.stdout.write(data[seen:].decode("utf-8", "replace"))
                sys.stdout.flush()
                seen = len(data)
            elif store.find(job.id).status not in jobs.ACTIVE:
                return 0
            else:
                time.sleep(0.3)
    except jobs.JobError as exc:
        ui.error(str(exc))
        return EXIT_USAGE
    except KeyboardInterrupt:
        ui.p()
        ui.info("(stopped following; the job keeps running)")
        return 0


def cmd_stop(args) -> int:
    ui = _ui(args)
    store = jobs.JobStore()
    try:
        job = jobs.stop(store, store.find(args.id))
    except jobs.JobError as exc:
        ui.error(str(exc))
        return EXIT_USAGE
    ui.good(f"stopped job {job.id}")
    return 0


def cmd_wait(args) -> int:
    ui = _ui(args)
    store = jobs.JobStore()
    try:
        job = store.find(args.id)
        deadline = time.time() + args.timeout if args.timeout else None
        while job.status in jobs.ACTIVE:
            if deadline and time.time() > deadline:
                ui.warn(f"still {job.status} after {args.timeout:.0f}s")
                return 124
            time.sleep(0.3)
            job = store.find(job.id)
    except jobs.JobError as exc:
        ui.error(str(exc))
        return EXIT_USAGE
    except KeyboardInterrupt:
        return 130
    _show_result(ui, job)
    return 0 if job.status == "done" else 1


def _show_result(ui: UI, job) -> None:
    lines = [(f"Task     {job.task[:200]}", None), (f"Status   {job.status}   backend {job.backend}   took {jobs.duration(job)}",
                                                  {"done": "green", "failed": "red"}.get(job.status, "yellow"))]
    if job.summary.strip():
        lines += [("", None), (job.summary.strip()[:1500], None), ("", None)]
    if job.error:
        lines.append((f"Error    {job.error}", "red"))
    lines.append((f"Changed  {', '.join(job.changed) if job.changed else 'none reported'}", "dim"))
    if job.branch:
        lines.append((f"Branch   {job.branch}" + (f"  commit {job.commit}" if job.commit else "  (no changes committed)"), "dim"))
        if job.diffstat:
            lines += [(l, "dim") for l in job.diffstat.splitlines()[-8:]]
        if job.commit:
            lines.append((f"Merge    onekey merge {job.id}    or    git merge {job.branch}", "dim"))
    if job.session_id:
        lines.append((f"Session  claude --resume {job.session_id}", "dim"))
    lines.append((f"Log      onekey logs {job.id}", "dim"))
    ui.panel(f"job {job.id}", lines, {"done": "green", "failed": "red"}.get(job.status, "yellow"))


def cmd_result(args) -> int:
    ui = _ui(args)
    try:
        _show_result(ui, jobs.JobStore().find(args.id))
    except jobs.JobError as exc:
        ui.error(str(exc))
        return EXIT_USAGE
    return 0


def cmd_merge(args) -> int:
    ui = _ui(args)
    store = jobs.JobStore()
    try:
        job = store.find(args.id)
        if job.status in jobs.ACTIVE:
            raise jobs.JobError("the job is still running")
        ui.good(jobs.merge_job(job))
        if args.cleanup:
            jobs.remove_worktree(job, delete_branch=True)
            store.update(job.id, worktree="")
            ui.good("removed the worktree and branch")
    except jobs.JobError as exc:
        ui.error(str(exc))
        return EXIT_USAGE
    return 0


def cmd_rm(args) -> int:
    ui = _ui(args)
    store = jobs.JobStore()
    try:
        job = store.find(args.id)
        if job.status in jobs.ACTIVE:
            if not args.force:
                raise jobs.JobError("the job is still running; stop it first or use --force")
            job = jobs.stop(store, job)
        jobs.remove_worktree(job, delete_branch=args.delete_branch)
        store.remove(job.id)
    except jobs.JobError as exc:
        ui.error(str(exc))
        return EXIT_USAGE
    ui.good(f"removed job {job.id}" + (f" (branch {job.branch} kept)" if job.branch and not args.delete_branch else ""))
    return 0



# --------------------------------------------------------------------------
# the harness: list, install hints, compare, pipeline, pick
# --------------------------------------------------------------------------

def _print_harness(ui: UI, infos, cfg) -> None:
    ui.p(ui.paint("agent backends", "bold") + "   (use with --backend NAME, a,b fallback chains, or auto)")
    for i in infos:
        mark = ui.paint(ui.sym["ok"], "green") if i.available else ui.paint("-", "yellow")
        ui.p(f"  {mark} {ui.paint(i.name.ljust(9), 'cyan')} {i.detail[:60]}")
        ui.p(f"      {ui.paint(i.description + ('   [read-only: ' + i.readonly + ']' if i.kind != 'custom' else ''), 'dim')}")
    rules = [r for r in (cfg.get("routing") or []) if isinstance(r, dict)]
    if rules:
        ui.p(ui.paint("routing rules (used by --backend auto)", "bold"))
        for r in rules:
            ui.p(f"  {str(r.get('match')).ljust(24)} -> {r.get('backend')}")
    ui.p(ui.paint("front-ends and tool servers", "bold"))
    deps = cwai.missing_deps()
    ui.p(f"  {ui.paint(ui.sym['ok'], 'green')} {ui.paint('tui'.ljust(9), 'cyan')} Code With AI terminal UI (bundled), started with your key: onekey tui"
         + (f"   [needs: {', '.join(deps)}]" if deps else ""))
    tools = goose_harness.enabled_tools(cfg)
    ui.p(f"  {ui.paint(ui.sym['ok'] if tools else '-', 'green' if tools else 'yellow')} {ui.paint('goose-mcp'.ljust(9), 'cyan')} "
         + (f"Goose tools in onekey's own agent: {', '.join(tools)}" if tools else "Goose's bundled tool servers for onekey's own agent: onekey goose tools"))
    missing = [i.name for i in infos if not i.available and i.name in harness.INSTALL_HINTS]
    if missing:
        ui.info("  not installed: " + ", ".join(missing) + "   (onekey harness install shows how)")


def _harness_install(args, ui: UI) -> int:
    wanted = args.words or list(harness.INSTALL_HINTS)
    for name in wanted:
        if name not in harness.INSTALL_HINTS:
            ui.warn(f"no install hint for '{name}' (known: {', '.join(harness.INSTALL_HINTS)})")
            continue
        title, how, url = harness.INSTALL_HINTS[name]
        found = {"claude": claude_harness.find_claude()}.get(name) or engine.find_external(name)
        ui.p(f"{ui.paint(title, 'bold')}  {ui.paint('(installed: ' + found + ')', 'green') if found else ui.paint('(not installed)', 'yellow')}")
        ui.p(f"    {how}")
        ui.p(f"    docs: {url}")
    ui.info("onekey never runs installers for you; run the command yourself and check the project's docs for current steps.")
    return 0


def _stage_ns(args, **over):
    ns = argparse.Namespace(**{k: v for k, v in vars(args).items() if k != "func"})
    for key, value in over.items():
        setattr(ns, key, value)
    return ns


def _wait_jobs(store, ids, ui: UI, label_for, poll: float = 0.5):
    """Wait for jobs, printing a line whenever one changes status. Ctrl-C leaves them running."""
    last = {}
    while True:
        current = [store.find(i) for i in ids]
        for j in current:
            if last.get(j.id) != j.status:
                last[j.id] = j.status
                ui.p(f"  {label_for(j).ljust(12)} {j.status:<8} {jobs.duration(j)}")
        if all(j.status not in jobs.ACTIVE for j in current):
            return current
        time.sleep(poll)


def _first_line(text: str, width: int = 90) -> str:
    for line in (text or "").strip().splitlines():
        if line.strip():
            return line.strip()[:width]
    return ""


def _harness_compare(args, ui: UI) -> int:
    task = " ".join(args.words).strip()
    if not task:
        ui.error('give the task: onekey harness compare "add input validation" --backends builtin,claude')
        return EXIT_USAGE
    cfg = config.load()
    infos = {i.name: i for i in _backend_infos(cfg, args)}
    wanted = [n.strip() for n in args.backends.split(",") if n.strip()] if args.backends else [n for n, i in infos.items() if i.available and n != "engine"]
    harness.parse_backend_arg(",".join(wanted) or "builtin", cfg)
    if "auto" in wanted:
        ui.error("compare needs explicit backends, not auto")
        return EXIT_USAGE
    runnable = []
    for n in wanted:
        if infos.get(n) and infos[n].available:
            runnable.append(n)
        else:
            ui.warn(f"skipping {n}: {infos[n].detail if n in infos else 'unknown'}")
    if not runnable:
        ui.error("no backend to compare. See: onekey harness list")
        return EXIT_USAGE
    if len(runnable) == 1:
        ui.warn("only one backend is available, so there is nothing to compare against")
    if args.dry_run:
        ui.p(f"would run '{task[:60]}' on: {', '.join(runnable)}, each in its own git worktree (dry run: nothing started)")
        return 0
    import uuid
    gid = uuid.uuid4().hex[:4]
    store = jobs.JobStore()
    started = {}
    for n in runnable:
        ns = _stage_ns(args, backend=n, worktree=True, name=f"cmp-{gid}-{n}", no_notify=True, harness_group=gid, prompt=[task], yes=args.yes)
        job = _submit_job(ns, task, ui.quiet())
        if job is None:
            ui.error(f"could not start {n}")
            for j in started.values():
                jobs.stop(store, store.find(j.id))
            return 1
        started[n] = job
        ui.p(f"  started {n.ljust(9)} job {job.id}  ({job.branch})")
    ui.p(f"racing {len(started)} agent(s) on: {task[:80]}")
    ids = [j.id for j in started.values()]
    try:
        done = _wait_jobs(store, ids, ui, lambda j: j.backend)
    except KeyboardInterrupt:
        ui.p()
        ui.info("(stopped waiting; the jobs keep running: onekey jobs, onekey harness pick ID)")
        return 130
    ui.panel(f"compare {gid}", _compare_lines(done), "cyan")
    ui.p("pick a winner:  onekey harness pick JOBID      inspect:  onekey result JOBID      all:  " + ", ".join(f"{j.backend}={j.id}" for j in done))
    return 0 if any(j.status == "done" for j in done) else 1


def _compare_lines(done):
    lines = []
    for j in sorted(done, key=lambda x: (x.status != "done", x.finished or 0)):
        stat = j.diffstat.strip().splitlines()[-1].strip() if j.diffstat.strip() else ("no changes" if j.status == "done" else "")
        mark = {"done": "ok  ", "failed": "FAIL", "stopped": "stop"}.get(j.status, j.status[:4])
        lines.append((f"{mark} {j.backend.ljust(9)} {jobs.duration(j).rjust(6)}  {stat}   [{j.id}]", {"done": "green", "failed": "red"}.get(j.status, "yellow")))
        first = _first_line(j.summary) or _first_line(j.error)
        if first:
            lines.append((f"       {first}", "dim"))
    return lines


def _harness_pick(args, ui: UI) -> int:
    if not args.words:
        ui.error("usage: onekey harness pick JOBID [--discard-others]")
        return EXIT_USAGE
    store = jobs.JobStore()
    try:
        job = store.find(args.words[0])
        if job.status in jobs.ACTIVE:
            raise jobs.JobError("the job is still running")
        group = job.args.get("harness_group")
        others = [j for j in store.list() if group and j.args.get("harness_group") == group and j.id != job.id]
        ui.good(jobs.merge_job(job))
        jobs.remove_worktree(job, delete_branch=True)
        store.update(job.id, worktree="")
        if args.discard_others:
            for j in others:
                if j.status in jobs.ACTIVE:
                    jobs.stop(store, j)
                jobs.remove_worktree(j, delete_branch=True)
                store.remove(j.id)
            if others:
                ui.good(f"discarded {len(others)} other attempt(s)")
        elif others:
            ui.info("kept the other attempts: " + ", ".join(f"{j.backend}={j.id}" for j in others) + "   (onekey rm ID --delete-branch, or pick --discard-others)")
    except jobs.JobError as exc:
        ui.error(str(exc))
        return EXIT_USAGE
    return 0


def _harness_pipeline(args, ui: UI) -> int:
    task = " ".join(args.words).strip()
    if not task:
        ui.error('give the task: onekey harness pipeline "add a /health endpoint"')
        return EXIT_USAGE
    cfg = config.load()
    infos = _backend_infos(cfg, args)
    avail = {i.name for i in infos if i.available}
    planner, builder, reviewer = harness.pipeline_defaults(infos)
    planner, builder, reviewer = args.planner or planner, args.builder or builder, args.reviewer or reviewer
    for role, name in (("planner", planner), ("builder", builder), ("reviewer", reviewer)):
        if name == "auto" or name not in harness.all_names(cfg):
            ui.error(f"--{role} must be one of: {', '.join(harness.all_names(cfg))}")
            return EXIT_USAGE
        if name not in avail and not (role == "reviewer" and args.no_review):
            ui.error(f"{role} backend '{name}' is not available. See: onekey harness list")
            return EXIT_USAGE
    workdir = _workdir(args.dir)
    a = analysis.analyze_task(task, analysis.scan_project(workdir))
    if a.risk == "high" and not args.yes:
        ui.error("this task looks risky (" + ", ".join(a.risk_flags) + "); the pipeline runs unattended. Re-run with --yes if you are sure.")
        return EXIT_USAGE
    if args.dry_run:
        ui.p(f"pipeline: plan={planner} (read-only) > build={builder} (own git worktree) > review={reviewer if not args.no_review else 'skipped'} (read-only)")
        ui.p("(dry run: nothing started)")
        return 0
    import uuid
    gid = uuid.uuid4().hex[:4]
    store = jobs.JobStore()
    stages = []

    def stage(label, backend, prompt, **over):
        ui.rule(f"{label} · {backend}")
        ns = _stage_ns(args, backend=backend, no_notify=True, harness_group=gid, prompt=[prompt], yes=True, **over)
        job = _submit_job(ns, prompt, ui.quiet())
        if job is None:
            raise jobs.JobError(f"could not start the {label} stage")
        done = _wait_jobs(store, [job.id], ui, lambda j, l=label: l)[0]
        stages.append((label, backend, done))
        return done

    try:
        before = harness.git_paths(workdir)
        plan = stage("plan", planner, harness.PLAN_PROMPT.format(task=task), worktree=False, name="", mode="readonly", agent="plan")
        if harness.git_paths(workdir) - before:
            ui.warn(f"the planner ({planner}) changed files even though it was asked not to: " + ", ".join(sorted(harness.git_paths(workdir) - before))[:200])
        if plan.status != "done":
            ui.panel("pipeline", _pipeline_lines(stages, None), "red")
            return 1
        plan_text = plan.summary.strip() or "(no plan was produced; work from the task alone)"
        build = stage("build", builder, harness.BUILD_PROMPT.format(task=task, plan=plan_text), worktree=True, name=f"pipe-{gid}", mode=None, agent=None)
        verdict = None
        if build.status == "done" and build.commit and not args.no_review:
            review = stage("review", reviewer, harness.REVIEW_PROMPT.format(task=task), worktree=False, name="", mode="readonly", agent="plan",
                           dir=build.run_cwd)
            verdict = harness.parse_verdict(review.summary) if review.status == "done" else "unclear"
            if harness.git_paths(build.run_cwd):
                ui.warn(f"the reviewer ({reviewer}) left uncommitted edits in {build.run_cwd}; they are not part of the build commit")
    except jobs.JobError as exc:
        ui.error(str(exc))
        return 1
    except KeyboardInterrupt:
        ui.p()
        ui.info("(stopped waiting; running stages continue in the background: onekey jobs)")
        return 130
    ok = build.status == "done"
    ui.panel("pipeline", _pipeline_lines(stages, verdict, build), "green" if ok else "red")
    if ok and build.commit:
        ui.p(f"merge it:  onekey merge {build.id}      look first:  onekey result {build.id}")
    elif ok:
        ui.warn("the builder finished without changing any files")
    return 0 if ok else 1


def _pipeline_lines(stages, verdict, build=None):
    lines = []
    for label, backend, j in stages:
        lines.append((f"{label.ljust(7)} {backend.ljust(9)} {j.status.ljust(7)} {jobs.duration(j).rjust(6)}  [{j.id}]",
                      {"done": "green", "failed": "red"}.get(j.status, "yellow")))
        first = _first_line(j.summary) or _first_line(j.error)
        if first:
            lines.append((f"        {first}", "dim"))
    if build is not None and build.diffstat.strip():
        lines += [("", None)] + [(l, "dim") for l in build.diffstat.strip().splitlines()[-5:]]
    if verdict:
        lines += [("", None), ({"approve": "Review verdict: APPROVE", "changes": "Review verdict: CHANGES NEEDED (read the findings: onekey result REVIEWID)",
                                 "unclear": "Review verdict: unclear (read the review output)"}[verdict], {"approve": "green", "changes": "yellow"}.get(verdict, "dim"))]
    return lines


def cmd_harness(args) -> int:
    ui = _ui(args)
    action = args.action
    if action == "list":
        _print_harness(ui, _backend_infos(config.load(), args), config.load())
        return 0
    if action == "install":
        return _harness_install(args, ui)
    if action == "compare":
        return _harness_compare(args, ui)
    if action == "pipeline":
        return _harness_pipeline(args, ui)
    return _harness_pick(args, ui)



# --------------------------------------------------------------------------
# Goose and the Code With AI terminal UI
# --------------------------------------------------------------------------

def cmd_goose(args) -> int:
    ui = _ui(args)
    cfg = config.load()
    action = args.action
    if action == "install":
        if not (args.clone or args.build):
            ui.p(ui.paint("Install Goose", "bold"))
            ui.p(f"  prebuilt CLI (easiest):   {goose_harness.RELEASE_INSTALL}")
            ui.p("  clone the source here:    onekey goose install --clone")
            ui.p("  clone and build it:       onekey goose install --clone --build      (needs Rust: https://rustup.rs; slow)")
            ui.p(f"  docs: {goose_harness.DOCS_URL}")
            ui.info("onekey only clones/builds when you pass --clone/--build, and never runs the curl installer for you.")
            return 0
        dest = Path(args.into).expanduser() if args.into else goose_harness.vendor_dir()
        if args.dry_run:
            ui.p(f"would clone {os.environ.get('ONEKEY_GOOSE_REPO') or goose_harness.REPO_URL} into {dest}" + (" and run cargo build --release -p goose-cli" if args.build else ""))
            return 0
        try:
            path = goose_harness.install(dest, build=args.build, cargo_args=shlex.split(args.cargo_args or ""), say=ui.p)
        except engine.EngineError as exc:
            ui.error(str(exc))
            return 1
        ui.good(f"goose source is in {path}")
        exe = goose_harness.find_goose()
        ui.p(f"  usable binary: {exe}" if exe else "  no binary yet: build it (--build) or install the prebuilt CLI, then run `onekey goose status`")
        return 0
    if action == "tools":
        exe = goose_harness.find_goose()
        if args.remove:
            removed = goose_harness.disable_tools(cfg, args.names or list(goose_harness.BUNDLED_MCP))
            config.save(cfg)
            ui.good("removed: " + (", ".join(removed) or "nothing was enabled"))
            return 0
        if not exe:
            ui.error("goose is not installed, so its tool servers cannot be started. See: onekey goose install")
            return 1
        names = list(goose_harness.BUNDLED_MCP) if args.all else (args.names or list(goose_harness.DEFAULT_MCP))
        try:
            added = goose_harness.enable_tools(cfg, exe, names)
        except engine.EngineError as exc:
            ui.error(str(exc))
            return EXIT_USAGE
        config.save(cfg)
        ui.good("enabled for onekey's own agent: " + ", ".join(added))
        ui.p("  they start with every session; the tools appear as mcp__goose-NAME__tool and obey your permission rules")
        return 0
    # status
    exe = goose_harness.find_goose()
    if exe:
        ui.p(f"goose        : {ui.paint('found', 'green')} {exe} {goose_harness.get_version(exe)}")
    else:
        ui.p(f"goose        : {ui.paint('not installed', 'yellow')}   (onekey goose install)")
    try:
        creds = providers.resolve(cfg, provider_override=args.provider, model_override=args.model, base_url_override=args.base_url,
                                  context_override=args.context)
        gid, _ = goose_harness.provider_for(creds)
        ui.p(f"your key     : {creds.provider} -> goose provider '{gid}', model {creds.model or '(auto)'}")
    except providers.KeyResolutionError:
        ui.p("your key     : none configured (goose can use its own: goose configure)")
    except engine.EngineError as exc:
        ui.p(f"your key     : {exc}")
    enabled = goose_harness.enabled_tools(cfg)
    ui.p(f"tool servers : {', '.join(enabled) if enabled else 'none enabled'}   (available: {', '.join(goose_harness.BUNDLED_MCP)})")
    ui.p(f"builtins     : {', '.join(cfg.get('goose_builtins') or ['developer'])}   (used by --backend goose)")
    return 0


def _run_tui(args, ui: UI) -> int:
    cfg = config.load()
    script = cwai.find_script(getattr(args, "script", None))
    if script is None:
        raise engine.EngineError("the Code With AI script was not found. Pass --script /path/to/code_with_ai.py (or set ONEKEY_CWAI).")
    try:
        creds = providers.resolve(cfg, provider_override=args.provider, model_override=args.model, base_url_override=args.base_url,
                                  context_override=args.context)
        creds = _with_model(creds, ui) if creds.local else creds
    except providers.KeyResolutionError:
        creds = None
        ui.warn("no key is configured, so the TUI will ask for its own provider and key (onekey setup connects it for good)")
    conf = cwai.settings(creds)
    cwai.check_endpoint(conf)
    workdir = _workdir(args.dir)
    cmd, env = cwai.build_launch(conf, script, getattr(args, "start", "chat") or "chat")
    if args.dry_run:
        ui.p(" ".join(shlex.quote(x) for x in cmd))
        if conf:
            ui.p(f"TUI provider {conf['provider']}, model {conf['model']}, endpoint {conf['endpoint'] or '(its default)'}, key {config.mask(conf['key'])} (passed through the environment)")
        ui.p(f"working directory {workdir}; missing dependencies: {', '.join(cwai.missing_deps()) or 'none'}")
        ui.p("(dry run: nothing started)")
        return 0
    if script == cwai.VENDORED and not getattr(args, "skip_deps_check", False):      # a custom script manages its own requirements
        cwai.ensure_deps(ui.p, (lambda q: ui.confirm(q, default=True)) if ui.tty else None, auto=getattr(args, "install_deps", False))
    ui.panel(f"{ui.sym['mark']} onekey {__version__} · Code With AI", [
        (f"{conf['provider'] if conf else 'its own setup'} {ui.sym['dot']} {conf['model'] if conf else ''}".strip(), "bold"),
        (_short_path(workdir), None), ("Ctrl-D or its exit command returns you here", "dim")])
    return cwai.launch(cmd, env, workdir)


def cmd_tui(args) -> int:
    return _run_tui(args, _ui(args))


def _error(ui: UI, message: str, creds=None) -> None:
    if creds is not None and creds.local and "network error" in message:
        message += f"  (is the local server running at {creds.base_url}?)"
    ui.error(message)


# --------------------------------------------------------------------------
# argument parsing
# --------------------------------------------------------------------------

def _common_options() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("-d", "--dir", default=".", help="project folder (default: .)")
    p.add_argument("--provider", help="provider id (anthropic, openai, ollama, ...)")
    p.add_argument("--model", help="model id, or provider/model (e.g. ollama/qwen2.5-coder)")
    p.add_argument("--base-url", help="custom API endpoint")
    p.add_argument("--context", type=int, help="context window in tokens (important for local models)")
    p.add_argument("--agent", help="build (default), plan (read-only), or a custom agent")
    p.add_argument("--mode", choices=MODES, help="auto: act freely, ask: confirm each change, readonly: look only")
    p.add_argument("--max-steps", type=int, help="most tool steps per task")
    p.add_argument("--preplan", "--plan", dest="preplan", action="store_true", help="ask the model for a written plan before acting")
    p.add_argument("--learn", choices=("auto", "ask", "off"), help="self-learning policy (default auto)")
    p.add_argument("--tool-mode", choices=("auto", "native", "prompt"), help="prompt = text-based tools for models without tool support")
    p.add_argument("--no-stream", action="store_true", help="wait for whole replies instead of streaming")
    p.add_argument("-c", "--continue", dest="cont", action="store_true", help="continue the last session in this folder")
    p.add_argument("--resume", type=int, metavar="ID", help="resume a session by id (see `onekey sessions`)")
    p.add_argument("--yes", action="store_true", help="do not ask for confirmation on risky tasks")
    p.add_argument("--dry-run", action="store_true", help="analyze and show what would happen, send nothing")
    p.add_argument("--no-color", action="store_true", help="plain output")
    p.add_argument("--backend", default="builtin", metavar="NAME",
                   help="builtin (onekey's agent, default), claude, opencode, hermes, engine, a custom one from the config, "
                        "a fallback chain like claude,builtin, or auto (routed by task and availability)")
    p.add_argument("--timeout", type=float, default=None, help="(external backends) stop after N seconds")
    p.add_argument("--claude-permission", choices=claude_harness.PERMISSION_MODES,
                   help="(claude backend) Claude Code permission mode; default follows --mode")
    p.add_argument("--max-turns", type=int, help="(claude backend) most agentic turns")
    p.add_argument("--max-budget-usd", type=float, help="(claude backend) stop after spending this much")
    p.add_argument("--headless", action="store_true", help=argparse.SUPPRESS)
    return p


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="onekey", description="A self-learning terminal coding agent for any model: one key, or none for local models.")
    parser.add_argument("--version", action="version", version=f"onekey {__version__}")
    sub = parser.add_subparsers(dest="command")
    common = _common_options()

    p = sub.add_parser("setup", help="save your key (or pick a local provider)")
    p.add_argument("--key", help="API key (prefer the hidden prompt or ONEKEY_API_KEY)")
    p.add_argument("--provider")
    p.add_argument("--model")
    p.add_argument("--base-url")
    p.add_argument("--engine", help="optional external engine command")
    p.add_argument("--no-store-key", action="store_true", help="do not write the key to disk")
    p.add_argument("--no-color", action="store_true")
    p.set_defaults(func=cmd_setup)

    for name, helptext in (("shell", "interactive terminal session (default)"), ("chat", "same as shell")):
        sub.add_parser(name, parents=[common], help=helptext).set_defaults(func=cmd_shell)
    p = sub.add_parser("run", parents=[common], help="give the agent a task and let it work")
    p.add_argument("prompt", nargs="+")
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("do", parents=[common], help="run a ready-made task (see `onekey tasks`)")
    p.add_argument("task", choices=sorted(tasks.TASKS))
    p.add_argument("target", nargs="?", default=".")
    p.add_argument("-n", "--notes", help="extra instructions")
    p.set_defaults(func=cmd_do)
    sub.add_parser("init", parents=[common], help="write AGENTS.md for this project").set_defaults(func=cmd_init)
    p = sub.add_parser("analyze", parents=[common], help="analyze a task and the project without running it")
    p.add_argument("prompt", nargs="+")
    p.set_defaults(func=cmd_analyze)
    sub.add_parser("undo", parents=[common], help="revert the last task's file changes").set_defaults(func=cmd_undo)

    p = sub.add_parser("models", help="list models on the provider (works for local servers)")
    p.add_argument("--provider"); p.add_argument("--model"); p.add_argument("--base-url"); p.add_argument("--context", type=int)
    p.add_argument("--providers", action="store_true", help="list known providers instead")
    p.add_argument("--no-color", action="store_true")
    p.set_defaults(func=cmd_models)

    p = sub.add_parser("memory", help="show or edit what the agent remembers")
    p.add_argument("action", nargs="?", default="show", choices=("show", "add", "forget", "clear"))
    p.add_argument("text", nargs="*")
    p.add_argument("--scope", choices=("user", "global", "project"), default=None)
    p.add_argument("-d", "--dir", default=".")
    p.add_argument("--no-color", action="store_true")
    p.set_defaults(func=cmd_memory)

    p = sub.add_parser("skills", help="list, show, review or archive learned skills")
    p.add_argument("action", nargs="?", default="list", choices=("list", "show", "archive", "review"))
    p.add_argument("name", nargs="?")
    p.add_argument("--days", type=int, default=60, help="idle days before a skill counts as stale")
    p.add_argument("-d", "--dir", default=".")
    p.add_argument("--no-color", action="store_true")
    p.set_defaults(func=cmd_skills)

    p = sub.add_parser("sessions", help="list saved sessions")
    p.add_argument("--all", action="store_true", help="all folders, not just this one")
    p.add_argument("-d", "--dir", default=".")
    p.add_argument("--no-color", action="store_true")
    p.set_defaults(func=cmd_sessions)
    p = sub.add_parser("search", help="search all earlier sessions")
    p.add_argument("query", nargs="+")
    p.add_argument("--no-color", action="store_true")
    p.set_defaults(func=cmd_search)
    p = sub.add_parser("agents", help="list agents (built-in and custom)")
    p.add_argument("-d", "--dir", default=".")
    p.add_argument("--no-color", action="store_true")
    p.set_defaults(func=cmd_agents)
    p = sub.add_parser("mcp", help="manage external tool servers (MCP)")
    p.add_argument("action", nargs="?", default="list", choices=("list", "add", "remove"))
    p.add_argument("name", nargs="?")
    p.add_argument("server_cmd", nargs="*", metavar="COMMAND")
    p.add_argument("-d", "--dir", default=".")
    p.add_argument("--no-color", action="store_true")
    p.set_defaults(func=cmd_mcp)

    p = sub.add_parser("bg", parents=[common], help="run a task in the background (any backend)")
    p.add_argument("prompt", nargs="+")
    p.add_argument("--worktree", action="store_true", help="work on a separate git branch/worktree so parallel jobs never clash")
    p.add_argument("--name", help="a short name for the job")
    p.add_argument("--no-notify", action="store_true", help="no desktop/phone notification when it finishes")
    p.set_defaults(func=cmd_bg)
    p = sub.add_parser("jobs", help="list background jobs")
    p.add_argument("--active", action="store_true", help="only running jobs")
    p.add_argument("--no-color", action="store_true")
    p.set_defaults(func=cmd_jobs)
    p = sub.add_parser("logs", help="show a background job's output")
    p.add_argument("id")
    p.add_argument("-f", "--follow", action="store_true", help="keep following until the job ends")
    p.add_argument("-n", "--lines", type=int, default=None, help="only the last N lines")
    p.set_defaults(func=cmd_logs)
    p = sub.add_parser("stop", help="stop a running background job")
    p.add_argument("id"); p.add_argument("--no-color", action="store_true")
    p.set_defaults(func=cmd_stop)
    p = sub.add_parser("wait", help="wait for a job to finish and show its result")
    p.add_argument("id"); p.add_argument("--timeout", type=float, default=None); p.add_argument("--no-color", action="store_true")
    p.set_defaults(func=cmd_wait)
    p = sub.add_parser("result", help="show a job's summary, changes and branch")
    p.add_argument("id"); p.add_argument("--no-color", action="store_true")
    p.set_defaults(func=cmd_result)
    p = sub.add_parser("merge", help="merge a worktree job's branch into your current branch")
    p.add_argument("id"); p.add_argument("--cleanup", action="store_true", help="then remove the worktree and branch")
    p.add_argument("--no-color", action="store_true")
    p.set_defaults(func=cmd_merge)
    p = sub.add_parser("rm", help="remove a job (and its worktree)")
    p.add_argument("id"); p.add_argument("--force", action="store_true", help="stop it first if running")
    p.add_argument("--delete-branch", action="store_true"); p.add_argument("--no-color", action="store_true")
    p.set_defaults(func=cmd_rm)
    p = sub.add_parser("_job")
    p.add_argument("id")
    p.set_defaults(func=cmd_job)

    p = sub.add_parser("goose", parents=[common], help="Goose: status, install (clone/build), and its tool servers for onekey's agent")
    p.add_argument("action", choices=("status", "install", "tools"))
    p.add_argument("names", nargs="*", help="tools: which bundled servers (computercontroller, autovisualiser, memory, tutorial)")
    p.add_argument("--clone", action="store_true", help="install: clone the Goose repository on this machine")
    p.add_argument("--build", action="store_true", help="install: also build the CLI with cargo (implies --clone)")
    p.add_argument("--into", help="install: where to clone (default: onekey's data folder)")
    p.add_argument("--cargo-args", help='install: extra cargo arguments, e.g. "--no-default-features --features portable-default"')
    p.add_argument("--all", action="store_true", help="tools: enable every bundled server")
    p.add_argument("--remove", action="store_true", help="tools: disable them again")
    p.set_defaults(func=cmd_goose)
    p = sub.add_parser("tui", parents=[common], help="open the bundled Code With AI terminal UI, connected with your key")
    p.add_argument("--start", choices=tuple(cwai.START_MODES), default="chat", help="its start screen (default: chat)")
    p.add_argument("--script", help="use another copy of code_with_ai.py (or set ONEKEY_CWAI)")
    p.add_argument("--install-deps", action="store_true", help="install the TUI's missing Python packages without asking")
    p.add_argument("--skip-deps-check", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_tui)
    p = sub.add_parser("harness", parents=[common], help="multi-agent harness: list, install, compare, pipeline, pick")
    p.add_argument("action", choices=("list", "install", "compare", "pipeline", "pick"))
    p.add_argument("words", nargs="*", help="compare / pipeline: the task; pick: the job id; install: backend names")
    p.add_argument("--backends", help="compare: comma-separated backends to race (default: every available one)")
    p.add_argument("--planner", help="pipeline: backend that plans (read-only)")
    p.add_argument("--builder", help="pipeline: backend that implements (own git worktree)")
    p.add_argument("--reviewer", help="pipeline: backend that reviews (read-only); defaults to a different one than the builder")
    p.add_argument("--no-review", action="store_true", help="pipeline: skip the review stage")
    p.add_argument("--discard-others", action="store_true", help="pick: delete the losing attempts")
    p.set_defaults(func=cmd_harness)
    sub.add_parser("tasks", help="list ready-made tasks").set_defaults(func=cmd_tasks)
    p = sub.add_parser("doctor", help="check the setup (add --ping to test it live)")
    p.add_argument("--ping", action="store_true", help="make one tiny request to the model")
    p.add_argument("--base-url")
    p.add_argument("--no-color", action="store_true")
    p.set_defaults(func=cmd_doctor)
    sub.add_parser("config", help="show saved settings (key masked)").set_defaults(func=cmd_config)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0].startswith("-") and argv[0] not in ("-h", "--help", "--version"):
        argv = ["shell"] + argv
    args, extra = parser.parse_known_args(argv)
    if extra:
        # words that follow a flag (`onekey goose tools --remove memory`) still belong to the command's list of names
        target = "names" if hasattr(args, "names") else "words" if hasattr(args, "words") else None
        if target and all(not e.startswith("-") for e in extra):
            setattr(args, target, list(getattr(args, target)) + extra)
        else:
            parser.error("unrecognized arguments: " + " ".join(extra))
    if args.command == "memory":
        args.scope_given = args.scope is not None
        args.scope = args.scope or "user"
    try:
        return args.func(args)
    except (config.ConfigError, providers.KeyResolutionError, engine.EngineError, llm.LLMError, claude_harness.HarnessError) as exc:
        UI().error(str(exc))
        return EXIT_USAGE
    except BrokenPipeError:
        # the reader went away (for example `onekey jobs | head`): exit quietly, not with a traceback
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except (OSError, ValueError):
            pass
        return 0
