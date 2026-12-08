# onekey

A self-learning coding agent for your terminal. It works with **any model**: one API key for hosted providers, or **no key at all** for local models (Ollama, LM Studio, llama.cpp, vLLM). Pure Python standard library, no dependencies; runs on Linux, macOS and Termux (Python 3.8+).

It combines the best ideas of two open-source terminal agents, implemented from scratch here (no code copied), and works as a **harness**: Claude Code, Goose, OpenCode, Hermes Agent or any CLI agent can be driven with the same key, raced, chained, and run **in the background**, with your TUI bundled:

| From [Hermes Agent](https://github.com/NousResearch/hermes-agent) (MIT) | From [OpenCode](https://github.com/sst/opencode) (MIT) |
| --- | --- |
| Persistent memory: user profile, notes, per-project notes | `build` and `plan` agents, plus research subagents |
| Skills the agent writes, loads on demand, and refines | Permission rules: allow / ask / deny with patterns |
| Full-text recall across all past sessions | `AGENTS.md` project instructions (global, repo, nested) |
| Reflection after real work decides what to remember | Undo, diff, resumable sessions |
| Context compression, stale-skill curation | Custom agents, custom slash commands, MCP servers |
| Profiles, provider-agnostic, key pools | Custom providers, `provider/model` names, local models |

```
╭─ task analysis ──────────────────────────────────────╮
│ Task      bugfix        Size   simple  ~5-10 steps    │
│ Risk      low           Mode   auto                   │
╰──────────────────────────────────────────────────────╯
▎ I'll have a subagent look at the code first.
  › explore: Where is add() defined and is there a test?
  › read_file calc.py          › read_file test_calc.py     (run in parallel)
  › edit_file calc.py
      -    return a - b
      +    return a + b
  › run_command python3 test_calc.py
✓ finished
✦ learned  memory/project: Run the tests with: python3 test_calc.py
✦ learned  skill/fix-arithmetic-bugs: Fix wrong operators in small math helpers
```

## One key in 60 seconds

```bash
git clone https://github.com/<your-username>/onekey.git && cd onekey
./install.sh                          # Python 3.8+, no other packages (Termux: pkg install python git first)

export ONEKEY_API_KEY="your-key"      # any hosted provider; the provider is detected from the key
# no key? use a local model instead:  onekey setup --provider ollama

onekey doctor --ping                  # proves the key works with one tiny request
cd ~/my-project && onekey             # start working (or: onekey tui for the Code With AI screen)
```

That is the whole setup: one key (or none for local models), nothing else to configure. Details in [docs/ONE-KEY.md](docs/ONE-KEY.md).

## Documentation

| Document | What it covers |
| --- | --- |
| [GUIDE.md](GUIDE.md) | Using it: upload to GitHub, install, first session, workflows, learning, Claude Code, background jobs, troubleshooting, cheat sheet |
| [docs/ONE-KEY.md](docs/ONE-KEY.md) | The one-key design: how the key is found, how the provider is detected, where the key goes and does not go |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | How it is built: modules, the agent loop, model layer, learning, jobs, files on disk, tests, how to extend it |

## Install

```bash
git clone https://github.com/<your-username>/onekey.git && cd onekey
./install.sh            # or: pip install .
```

## Connect a model

```bash
onekey setup                      # hosted: paste one key; the provider is detected from it
onekey setup --provider ollama    # local: no key needed
onekey doctor --ping              # sends one tiny request to prove it works
```

Or skip setup: `export ONEKEY_API_KEY=...` (any provider), a provider's own variable (`ANTHROPIC_API_KEY`...), or
`ONEKEY_API_KEYS=key1,key2` to rotate keys automatically when one is rate-limited.

| Provider | How |
| --- | --- |
| Anthropic, OpenAI, Google, Groq, OpenRouter, xAI, Mistral, DeepSeek, Together, Fireworks, Cerebras | key |
| Ollama, LM Studio, llama.cpp, vLLM | `--provider ollama` etc., no key, model auto-detected from the server |
| Anything OpenAI-compatible | `--base-url http://host:port/v1` or a `providers` entry in the config |

Models can be written `provider/model`: `onekey --model ollama/qwen2.5-coder:7b`, `--model openrouter/anthropic/claude-sonnet-4.5`.
`onekey models` lists what a server offers; `onekey models --providers` lists all known providers.

**Local models.** Models without native tool calling are detected automatically and driven through text-based tools
(`--tool-mode prompt` forces it). Set `--context N` to your model's real context window (Ollama defaults are small unless raised),
because compression is triggered from it. Remote endpoints must use https unless the host is on a private network.

## Use

```bash
onekey                                  # interactive session in this folder
onekey run "fix the crash on empty input"
onekey run --agent plan "add a /health endpoint"      # read-only: investigates and plans, changes nothing
onekey run -c "now add a test for it"                 # continue the last session in this folder
onekey do review src/                                 # ready-made tasks: fix-bugs add-tests refactor document review ...
onekey init                                           # write AGENTS.md for the project
onekey undo                                           # revert the last task's file changes, even in a later run
```

Inside the session: `/plan` `/build` `/agent` `/mode` `/model` `/undo` `/diff` `/compact` `/init` `/memory` `/remember` `/forget`
`/skills` `/learn` `/sessions` `/resume` `/search` `/analyze` `/preplan` `/status` `/help`. Tab completes. Ctrl-C stops a running task and keeps the session.

### What it does for each task

1. **Analyzes** the project and request: type, size, risk, git state. Review/explain tasks run read-only automatically; risky ones ask first.
2. **Works autonomously** with streaming output. Independent reads run in parallel; writes and commands run one at a time.
3. **Verifies** by running tests or the code, then reports what changed with a diff.
4. **Learns** (when the task was substantial): a reflection pass saves short facts (your preferences, the exact test command) to memory
   and repeatable procedures as skills. Next session they are in context automatically. Skills load on demand, so they cost almost nothing until needed.

### Self-learning controls

`learn` is `auto` (default), `ask` (confirm each item) or `off`: `--learn ask`, `/learn off`, or `"learn"` in the config.

```bash
onekey memory                     # see everything remembered (plain Markdown files you can edit)
onekey memory add "Prefers pytest"       onekey memory forget pytest
onekey skills                     # list with usage; `skills show NAME`, `skills review`, `skills archive NAME`
onekey sessions   onekey search "rsync deploy"      # recall across every past session
```

Memory refuses secrets and instruction-like text, is size-capped, and files are private (`0600`). Reflection sees a digest of what you asked and
which tools ran, never raw file contents. Still, memory is injected into future prompts: **use `--learn ask` or `off` in repositories you do not trust.**

### Extending it

- **Agents**: `.onekey/agents/NAME.md` (frontmatter: `description`, `mode: primary|subagent`, `readonly`, `tools`; body = system prompt).
- **Commands**: `.onekey/commands/NAME.md` with `$ARGUMENTS`, optional `agent:`. Run as `/NAME args`.
- **Skills**: `.onekey/skills/NAME/SKILL.md`. Also reads `.opencode/skills` and `~/.hermes/skills` (read-only).
- **Instructions**: `AGENTS.md` at the repo root, in subfolders (loaded when the agent reads there), and `~/.config/onekey/AGENTS.md`.
- **MCP tools**: `onekey mcp add NAME COMMAND [ARGS]`; tools appear as `mcp__NAME__tool` and obey the permission rules.
- **Permissions** in the config:
  ```json
  "permissions": [
    {"tool": "run",   "pattern": "git status*",       "action": "allow"},
    {"tool": "run",   "pattern": "python -m pytest*", "action": "allow"},
    {"tool": "write", "pattern": "*.env",             "action": "deny"}
  ]
  ```
  Last match wins. `deny` applies in every mode; `allow` never matches chained commands (`;`, `&&`, `|`, `$(`...) and never overrides read-only mode.
- **Profiles**: `ONEKEY_PROFILE=work` gives separate config, memory, skills and sessions.
- **Other agents**: `--backend claude|opencode|hermes` hands the task to an installed Claude Code, OpenCode or Hermes Agent.

## The agent harness

onekey is also a harness: one front door for every coding agent you have. Each one is a **backend** you choose with `--backend`:

| Backend | What it is | Needs |
| --- | --- | --- |
| `builtin` (default) | onekey's own agent: any model, memory, skills, learning, undo | your key, or a local model |
| `claude` | Claude Code, run headlessly | `claude` installed |
| `goose` | the Goose agent with its developer tools | `goose` installed |
| `opencode` | OpenCode (`opencode run`) | `opencode` installed |
| `hermes` | Hermes Agent (`hermes chat -q`) | `hermes` installed |
| `engine` | any command set with `ONEKEY_ENGINE` | that command |
| your own | any CLI agent, described in the config (below) | that tool |

`onekey harness list` shows what is installed; `onekey harness install` prints how to get the missing ones (it never runs installers for you).
Whatever backend runs, onekey adds your memory and skills to the prompt, captures the output, detects which files changed (through git), records the session so
`onekey search` finds it later, and runs the same learning step afterwards.

```bash
onekey run --backend goose "add input validation"          # one backend
onekey run --backend claude,builtin "..."                  # fallback chain: next one runs if the first is missing or fails
onekey run --backend auto "..."                            # routed by task and availability, with the rest as fallbacks
onekey bg --backend opencode --worktree "..."              # any backend works as a background job
```

`auto` prefers onekey's own agent for ordinary tasks and Claude Code, OpenCode or Goose for large ones, and skips anything not installed. Override it with rules in the config:
`"routing": [{"match": "review|audit", "backend": "claude"}]` (`match` is a regex, or a task type such as `docs`).

**Add any other agent** without writing code:

```json
"backends": {"aider": {"command": ["aider", "--yes-always", "--message", "{prompt}"], "env": {"EXTRA": "1"}, "model_args": ["--model", "{model}"]}}
```

`{prompt}`, `{model}`, `{provider}` and `{cwd}` are filled in (the prompt is appended if `{prompt}` is absent). Then `onekey run --backend aider "..."`. Check each tool's own docs for its flags.

**Race several agents on one task**, each in its own git worktree, then keep the best result:

```bash
onekey harness compare "add input validation" --backends builtin,claude,goose
onekey harness pick JOBID                    # merge the winner (add --discard-others to delete the rest)
```

**Plan, build and review with different agents** (the plan and review stages are read-only; the build happens on its own branch):

```bash
onekey harness pipeline "add a /health endpoint" --planner claude --builder builtin --reviewer goose
onekey merge BUILDJOBID                      # after reading the verdict
```

Read-only is enforced for `builtin`, `claude` and `opencode` (its plan agent); for `goose`, `hermes` and custom agents it is requested in the prompt, and onekey tells you if files changed anyway.
In the interactive session: `/backend NAME` sends your messages to another agent, `/harness` lists them.

## Goose

[Goose](https://github.com/aaif-goose/goose) (Apache-2.0) is integrated two ways, both driven by your single key:

1. **As a backend**: `onekey run --backend goose "..."` runs `goose run --no-session --provider P --model M --with-builtin developer -t ...`.
   The key is handed over under the provider's own variable together with `GOOSE_PROVIDER`, `GOOSE_MODEL`, `GOOSE_MODE=auto` and `GOOSE_DISABLE_KEYRING=1`, so Goose never prompts and never touches the keychain.
   Supported from one key: Anthropic, OpenAI, Google, OpenRouter, xAI and Ollama. For any other provider run `goose configure` once and use `--backend goose` without a key.
2. **Its tools inside onekey's own agent**: `onekey goose tools` registers Goose's bundled MCP servers (`goose mcp computercontroller`; `--all` adds `autovisualiser`, `memory`, `tutorial`),
   so onekey's agent can use them with *any* model, under your permission rules and read-only modes. (Goose's `developer` extension runs inside Goose itself, so it comes with `--backend goose`.)

```bash
onekey goose status                       # is it installed, how your key maps, which tool servers are on
onekey goose install                      # shows the options (prebuilt installer, or clone and build)
onekey goose install --clone              # clone the repository onto this machine (nothing is bundled in onekey)
onekey goose install --clone --build      # ...and build it with cargo (needs Rust; slow and memory hungry)
onekey goose tools [--all] [--remove]
```

The easiest way to install the CLI is the project's own installer (`curl -fsSL https://github.com/aaif-goose/goose/releases/download/stable/download_cli.sh | bash`);
onekey prints it but never runs it. A build from a clone is found automatically. `onekey run --backend goose --mode ask` is refused, because Goose's approval prompts need its own terminal UI.

## Code With AI terminal UI

Your Code With AI TUI is bundled (unmodified, see `src/onekey/vendor/NOTICE.md`) and opens already connected with the same single key:

```bash
onekey tui                    # chat screen in this folder
onekey tui --start editor     # or: ai-only, menu (its own start menu)
onekey tui --provider ollama  # a local model through its custom provider
```

onekey resolves the key, provider and model like any command, then starts the TUI through a small runner that gives it those settings in memory and skips its first-run menus.
The key travels in the environment (never on a command line), is removed from it before the TUI starts, and is **not written to the TUI's own config file**.
Anthropic, OpenAI, Groq, Gemini, OpenRouter, Together, Mistral and Cerebras map to its native providers; everything else (xAI, DeepSeek, Ollama, LM Studio, gateways) goes through its OpenAI-compatible custom provider.
Inside onekey's session, `/tui` opens it and returns when you leave. It needs `requests`, `pygments`, `prompt_toolkit`, `flask` and `pyTelegramBotAPI`;
instead of installing them silently, onekey asks (or use `--install-deps`). To use a newer copy of your TUI: `--script PATH` or `ONEKEY_CWAI`.

## Claude Code harness

Use Claude Code as the engine while keeping onekey's memory, skills, analysis and learning loop:

```bash
onekey run --backend claude "refactor the parser and run the tests"
onekey do review --backend claude                  # read-only: runs Claude Code in plan mode
onekey run --backend claude --max-turns 20 --max-budget-usd 2 --model sonnet "..."
```

What the harness does (it runs `claude -p --output-format stream-json --verbose`):

- **Your memory and skills go in**: remembered facts are appended to Claude Code's system prompt; skills are listed with the path to read them.
- **Its events come out**: messages, tool calls, results and errors render in onekey's terminal UI; the final result, cost and session id are shown
  (`claude --resume <id>` continues it in Claude Code).
- **Permissions are translated**: `--mode auto` becomes `acceptEdits` plus an allow-list of common test/build commands and your `allow`/`deny` run rules;
  `ask` becomes `default`; `readonly` and `--agent plan` become `plan`. Override with `--claude-permission` (for example `bypassPermissions`, at your own risk).
- **It learns**: after a substantial run, the same reflection step saves memory and skills (needs an Anthropic key; skipped if Claude Code uses its own login).
- **Secrets are scrubbed** from Claude Code's environment, except what its own login needs (`ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`).
- Runs are searchable later with `onekey search`. `onekey doctor` shows whether `claude` is installed and logged in.

Note: onekey's `undo` journal covers its built-in agent only; for Claude Code work, use git (or a worktree job, below).
Claude Code also has its own `claude --bg` / `claude agents`; onekey's jobs below work the same way for every backend, so they are interchangeable.

## Background jobs

Run any task detached from your terminal, with any backend (built-in, `claude`, `opencode`, `hermes`):

```bash
onekey bg "update the dependencies and run the tests"
onekey bg --backend claude --worktree --name docs "write API docs for src/"     # isolated git branch
onekey jobs                      # status of everything (add --active for running only)
onekey logs docs -f              # follow live; Ctrl-C stops following, not the job
onekey wait docs                 # block until it finishes, then show the result
onekey result docs               # summary, changed files, branch, diffstat
onekey merge docs --cleanup      # merge its branch into yours and remove the worktree
onekey stop docs    onekey rm docs [--force] [--delete-branch]
```

- **Worktree isolation (`--worktree`)**: the job works on its own branch `onekey/<id>` in a separate checkout, and its changes are committed there when it ends.
  Run several jobs in parallel without them touching each other or your working folder. Review with `onekey result`, then `merge`. (Untracked and ignored files, such as `.env`
  or `node_modules`, are not in a fresh worktree.)
- **Unattended means no prompts**: a background job can never wait for your approval, so `ask` mode declines what it would have asked, and risky-looking tasks
  (delete, deploy, force...) are refused unless you confirm in advance with `--yes`. Use permission rules to pre-approve the commands you trust.
- **Notifications** when a job finishes: `termux-notification` (Termux), `notify-send` (Linux) or `osascript` (macOS); `--no-notify` to skip.
- Jobs survive closing the terminal. A job whose process dies is marked `failed` with the reason. Logs and results live under onekey's data folder.
- From the interactive session: `/bg [--worktree] <task>`, `/jobs`, `/logs <id>`.
- Needs Linux, macOS or Termux.

## Performance

Streaming with live rendering; keep-alive connections; Anthropic prompt caching (system, tools and conversation prefix);
parallel read-only tool calls; subagents that keep research out of the main context; automatic compression at 50% of the context window
(old tool output trimmed first, then summarized); retries with backoff and key rotation.

## Safety

An autonomous agent can change files and run commands. onekey adds guard rails but **is not a sandbox**:

- File tools stay inside the project folder (symlinks out are refused); `.git` is never touched. Every task's changes can be undone.
- Commands run with secret-looking environment variables removed (`*_API_KEY`, `*_TOKEN`, `*_SECRET`, `ONEKEY_*`...), so the agent cannot read your key.
- A deny-list blocks obviously destructive commands (`sudo`, `rm -rf` on root/home/wildcards, `git push`, `curl | sh`). Use `--mode ask` when in doubt.
- Keys are redacted from error messages and never sent over plain http to a public host. Stored in `~/.config/onekey/config.json` (`0600`) or nowhere (`ONEKEY_API_KEY`).
- File contents and prompts the agent reads go to the model provider you chose (nothing leaves your machine with a local model).

## Settings

`~/.config/onekey/config.json` (see `onekey config`). Useful keys: `provider`, `model`, `base_url`, `context`, `mode`, `learn`, `stream`,
`tool_mode`, `compact_at`, `permissions`, `providers`, `mcp`, `backends`, `routing`, `goose_builtins`. Environment: `ONEKEY_API_KEY`, `ONEKEY_API_KEYS`, `ONEKEY_PROVIDER`, `ONEKEY_MODEL`,
`ONEKEY_BASE_URL`, `ONEKEY_PROFILE`, `ONEKEY_CONFIG`, `ONEKEY_DATA`, `ONEKEY_TIMEOUT`, `ONEKEY_CLAUDE_BIN`, `ONEKEY_GOOSE_BIN`, `ONEKEY_GOOSE_DIR`, `ONEKEY_GOOSE_REPO`, `ONEKEY_CWAI`, `NO_COLOR`.

## Run it from source (no install)

```bash
git clone https://github.com/<your-username>/onekey.git && cd onekey
PYTHONPATH=src python3 -m onekey --help
PYTHONPATH=src ONEKEY_API_KEY="your-key" python3 -m onekey      # same as the `onekey` command
```

Uninstall: `pip uninstall onekey-agent` (or `pipx uninstall onekey-agent`); your settings and learned data live in `~/.config/onekey` and `~/.local/share/onekey` and can be deleted.

## Build it, test it

```bash
pip install .                                  # builds and installs the `onekey` command (setuptools, no dependencies)
PYTHONPATH=src:tests python3 -m unittest discover -s tests      # 363 tests, offline, about 45 seconds
```

## Project layout

```
onekey/
├── README.md  GUIDE.md  LICENSE  pyproject.toml  install.sh  .gitignore
├── docs/
│   ├── ONE-KEY.md             how the single key works
│   └── ARCHITECTURE.md        how it is built
├── src/onekey/                25 modules, standard library only
│   ├── cli.py                 commands, interactive shell, harness and job commands
│   ├── agent.py  tools.py  permissions.py  agents.py  analysis.py       the agent
│   ├── llm.py  providers.py  config.py                                   models, one key, settings
│   ├── memory.py  skills.py  learning.py  store.py  instructions.py     learning and recall
│   ├── harness.py  claude_harness.py  goose_harness.py  engine.py       the backends and how to choose between them
│   ├── jobs.py  mcp.py  commands.py                                      background jobs, extensions
│   ├── cwai.py  cwai_runner.py  vendor/                                  the bundled Code With AI TUI
│   └── ui.py  tasks.py
└── tests/                     363 tests, mock provider server, fakes for every external agent
```

## Development

```bash
PYTHONPATH=src:tests python3 -m unittest discover -s tests
```

The tests run the whole agent (streaming, tools, memory, skills, subagents, compression, learning, MCP, CLI, background jobs, git worktrees) against a local mock provider,
a fake MCP server, a fake Claude Code and other fake agents: no network, no API key.

## License

MIT. Hermes Agent, OpenCode, Goose (Apache-2.0) and Claude Code are separate projects by their own authors; onekey is not affiliated with them and does not include their code.
The bundled Code With AI TUI is the author's own project, included unmodified under its own license (see `src/onekey/vendor/NOTICE.md`).
