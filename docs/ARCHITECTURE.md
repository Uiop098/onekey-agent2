# How onekey is built

onekey is a terminal coding agent and agent harness in about 6,700 lines of Python with **no third-party dependencies** (standard library only, Python 3.8+), covered by 363 tests. It also bundles the author's Code With AI terminal UI unmodified (193 KB, in `vendor/`).
It takes design ideas from two open-source agents, Hermes Agent (persistent memory, self-written skills, recall, reflection) and OpenCode (build/plan agents,
permission rules, AGENTS.md, undo, MCP), and adds a harness over Claude Code, Goose, OpenCode, Hermes and custom agents, background jobs, and the bundled TUI. All onekey code is original; no code from those projects is copied.

## Layers

```
                         cli.py   (commands, interactive shell, slash commands)
                           │
        ┌──────────────────┼───────────────────────────────┐
   Session (cli)     backends                         background jobs
   analysis.py       harness.py ── claude_harness.py  goose_harness.py  engine.py     jobs.py  (+ `_job` runner in cli)
        │                 │   (claude / goose / opencode / hermes / engine / custom)   cwai.py ── cwai_runner.py ── vendor/
     agent.py  ◄── agents.py, learning.py, memory.py, skills.py, instructions.py, store.py
        │
   tools.py ── permissions.py ── mcp.py            llm.py ◄── providers.py ◄── config.py
   (Sandbox: files, commands, undo)                (Transport, clients, text tools)
        │
     ui.py  (terminal rendering)                     tasks.py, commands.py (prompt templates)
```

## Modules

| Module | Responsibility |
| --- | --- |
| `cli.py` | argparse commands; `Session` ties model, tools, memory, skills and agent together; interactive shell and `/commands`; job commands and the internal `_job` runner |
| `providers.py` | provider table (hosted + local), `provider/model` specs, **one-key resolution**, context windows, custom providers |
| `config.py` | settings file, profiles, data folder locations, key masking |
| `llm.py` | HTTP `Transport` (keep-alive, retries, key rotation, redaction); Anthropic and OpenAI-style clients with streaming; prompt caching; text-based tools; `AdaptiveClient` |
| `agent.py` | the loop: call model, run tools (reads in parallel), compress context, subagents, persistence, learning hook |
| `tools.py` | `Sandbox`: list/read/search/write/edit/run inside one folder; permission checks; undo journal; tool registry |
| `permissions.py` | allow/ask/deny rules with glob patterns; chained commands never match `allow` |
| `analysis.py` | project scan and task classification (type, size, risk); optional model-written plan |
| `agents.py` | `build`, `plan`, `explore` and custom markdown agents |
| `memory.py` | Markdown memory (user / global / project) with secret and injection filters, size caps |
| `skills.py` | `SKILL.md` skills: discovery, progressive loading, save/patch/archive, usage-based curation |
| `learning.py` | after substantial work, one reflection call decides what to remember; policy `auto` / `ask` / `off` |
| `store.py` | SQLite: resumable sessions, full-text recall (FTS5, with a fallback), skill statistics |
| `instructions.py` | `AGENTS.md` loading (global, repo root down to the folder, nested on demand) |
| `commands.py` | custom slash commands from markdown |
| `mcp.py` | MCP client over stdio; external tools become `mcp__server__tool` |
| `claude_harness.py` | run `claude -p` with stream-json, translate permissions, inject memory, parse events |
| `harness.py` | the registry of backends: availability, `--backend` parsing (names, fallback chains, `auto`), routing rules, custom command templates, git change detection, pipeline prompts |
| `goose_harness.py` | find/clone/build Goose, map your key onto its provider ids and environment, register its bundled MCP servers as tools |
| `cwai.py`, `cwai_runner.py` | find and launch the bundled TUI: provider mapping, dependency consent, endpoint safety; the runner swaps two start-up hooks so it opens connected |
| `vendor/code_with_ai.py` | the author's TUI, byte-identical to the repository blob (a test pins the hash) |
| `engine.py` | generic engine and `opencode` / `hermes` command adapters |
| `jobs.py` | background job store, detached spawn, stop, git worktrees, notifications |
| `ui.py` | colour, boxes, streaming markdown, diff, spinner; plain output when piped |
| `tasks.py` | ready-made prompts for `onekey do` |

## What happens when you run a task

1. **Resolve** (`providers.resolve`): key, provider, endpoint, model and context window from flags, environment and config. Local providers need no key; a model is discovered from the server.
2. **Session** (`cli.Session`): builds the client, opens the store, loads memory, skills, `AGENTS.md`, agents and MCP tools, creates the `Sandbox` with your permission rules, and resumes a session if asked.
3. **Analyze** (`analysis`): scan the folder, classify the request; read-only tasks switch to read-only mode; high-risk tasks ask first.
4. **Loop** (`agent.Agent.run`), repeated until the model stops calling tools or calls `finish`:
   compress the conversation if it passed the budget → one streamed model call → run the requested tools → feed results back.
5. **Finish**: save the session and index it for recall, show the summary and diff, run the **reflection** that may write memory and skills, save the undo journal.

## Key design decisions

- **Neutral conversation format.** Messages are stored as `user` / `assistant(+tool_calls)` / `tool(results)` and converted per provider on the wire. Sessions, compression and text-tool mode all work on this one shape.
- **Streaming everywhere, one connection.** Server-sent events render live; the connection is kept alive (and drained after each stream so it stays correctly framed). Anthropic requests mark the system prompt, tools and conversation prefix for caching.
- **Tools through text when needed.** If a model rejects native tools, `AdaptiveClient` switches (once) to a protocol of fenced `tool` blocks parsed from the reply, with a filter that hides the blocks while streaming.
- **Parallel reads, serial writes.** When a turn requests only read-only tools they run in a thread pool; anything that changes state runs one at a time.
- **Context control.** At about half the context window: old tool output is trimmed first, then the oldest messages are summarized. A "context too long" error from the provider triggers the same compression and one retry. `delegate` hands research to a read-only subagent so its reading never enters the main context.
- **Guard rails are layered.** Path confinement (symlinks resolved), a command deny-list, permission rules (`deny` wins in every mode, `allow` never overrides read-only), scrubbed environments, redaction, and an undo journal (persisted, so `onekey undo` works from a later run).
- **Learning is conservative.** The reflection step sees a digest (what was asked, which tools ran, errors), never file contents; memory refuses secrets and instruction-like text; everything is plain Markdown you can read and edit; `ask` mode confirms each item.
- **Backends are interchangeable.** Built-in, Claude Code, Goose, OpenCode, Hermes, a generic engine and any config-defined CLI sit behind `--backend`. A value can be a name, a fallback chain (`a,b`) or `auto` (routing rules, then availability). Background jobs, compare and pipeline wrap any of them.
- **External agents are first-class citizens.** `_external` adds your memory to their prompt, captures output, finds the files they changed through `git status` before and after, records the session for recall, and runs the learning step, so every backend feeds the same memory.
- **Compare and pipeline are built on jobs.** `harness compare` starts one worktree job per backend and waits; `pick` merges one. `harness pipeline` chains three jobs (plan read-only, build in a worktree, review read-only inside the build's worktree) and parses a verdict. No new process machinery.
- **One project, one memory.** `memory.canonical_root` maps a git worktree back to its main repository, so jobs running in worktrees share the project's memory instead of starting empty.
- **The TUI is hooked, not forked.** `cwai_runner.py` loads the script as a module, swaps `ensure_ai_ready` and `choose_startup_mode`, then calls its own `main()`. Tests parse the real file to pin the hooks it depends on, and a smoke test runs the real file through the runner (only uninstalled third-party libraries are stubbed).
- **Goose through two doors.** As a backend it gets the key via its own environment variables with keyring disabled. Its bundled MCP servers (`goose mcp NAME`, a fixed set of four read from its source) become tools of onekey's agent through the existing MCP client.
- **Background jobs are ordinary processes.** `bg` writes a job record, spawns `python -m onekey _job ID` in its own session (so `stop` can end the whole process group), and the runner re-creates the original options in headless mode (no prompts). `--worktree` runs it in `git worktree add -b onekey/ID` and commits the result there.

## Files on disk

```
~/.config/onekey/              config.json (0600), AGENTS.md (global), agents/, commands/    [profiles/NAME/ with ONEKEY_PROFILE]
~/.local/share/onekey/         onekey.db         sessions, recall index, skill statistics
                               memory/USER.md, memory/MEMORY.md      user profile and global notes
                               projects/<hash>/MEMORY.md             notes about one project
                               skills/NAME/SKILL.md, skills-archive/ learned skills
                               undo/<hash>.json                      last tasks' file snapshots
                               jobs/ID/job.json, jobs/ID/log.txt     background jobs
                               worktrees/ID/                         isolated checkouts for jobs
                               vendor/goose/                         clone made by `onekey goose install --clone`
                               history                               shell history
<project>/.onekey/             agents/, commands/, skills/           project-specific extras
<project>/AGENTS.md            project instructions
```

`ONEKEY_CONFIG` and `ONEKEY_DATA` relocate the first two.

## Testing

`PYTHONPATH=src:tests python3 -m unittest discover -s tests` runs everything offline in about 45 seconds.

- `mock_api.py` is a small local HTTP server that speaks the Anthropic and OpenAI wire formats (plain JSON and streaming), so the **real** client, transport, agent loop and CLI are exercised end to end.
- Fakes stand in for external programs: `fake_claude.py` (stream-json), `fake_goose.py` (agent and MCP server), `fake_agent.py` (opencode, hermes, custom), `fake_mcp.py`, `fake_engine.py`, `fake_cargo.py`, a stub TUI, and scripts for `notify-send`. Goose is cloned from a local git repository in the tests.
- Background-job tests start real detached processes and use real git repositories and worktrees.
- Bugs these tests found during development included a keep-alive framing error after streams and a provider-matching mistake that could have reused a saved key for the wrong provider.

| Area | Tests | Area | Tests |
| --- | --- | --- | --- |
| agent loop, memory tools, subagents, compression, learning | 29 | model layer (streaming, caching, rotation, text tools) | 29 |
| state: store, memory, skills, permissions, undo | 29 | background jobs and worktrees | 32 |
| CLI end to end | 47 | Claude Code harness | 25 |
| tools and sandbox | 14 | providers and one-key rules | 13 |
| analysis and UI | 13 | engine adapters, MCP, config | 21 |
| harness: registry, routing, chains, compare, pipeline | 48 | Goose: mapping, install, backend, tool servers | 29 |
| bundled TUI: contract, launcher, runner, real file | 34 | | |

## Extending it

- **A provider:** add a `Provider(...)` line in `providers.py`, or a `"providers"` entry in the config (`base_url`, `key_env`, `protocol`, `default_model`, `context`, `keyless`).
- **A tool:** `sandbox.register(spec, fn, kind)`; `kind` decides permissions and whether it can run in parallel (`read`), as `memory` and `delegate` do in `agent._register_tools`.
- **A backend:** add a command builder in `engine.py` (or a harness module like `claude_harness.py`) and a choice in `--backend`.
- **A command, agent or skill:** a markdown file under `.onekey/`; no code needed.

## Known limits

- Not a sandbox: it limits file tools and blocks obviously destructive commands, but a shell command can do what your user can.
- Tested against mock servers and fakes, not live provider APIs; default model names and the `opencode` / `hermes` flags are best-known values (`--model` overrides).
- The Goose flags and provider ids were read from its source and docs, but the real `goose` binary was not run. The TUI's hooks were verified against the real file, but its interactive screens were not driven (they need `prompt_toolkit` and a terminal).
- Goose's `developer` tools are in-process, so they are only available through `--backend goose`; the four `goose mcp` servers are what onekey's own agent can borrow.
- Local models vary widely in tool use; larger ones do far better.
- Background jobs and worktrees need Linux, macOS or Termux.
