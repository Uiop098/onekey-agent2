# onekey: step-by-step guide

## 0. Put it on GitHub

From the unzipped folder (replace `YOU`):

```bash
cd onekey-agent
git init -b main
git add -A
git commit -m "Initial commit"

# with the GitHub CLI (easiest; Termux: pkg install gh, then gh auth login)
gh repo create onekey --private --source=. --push

# or without it: create an EMPTY repo named "onekey" on github.com, then
git remote add origin https://github.com/YOU/onekey.git
git push -u origin main
```

Private is the safe default; make it public later in the repo's Settings. The `.gitignore` already keeps keys and `config.json` out.
If asked for a password on `git push`, use a personal access token (Settings, Developer settings, Tokens), not your account password.

## 1. Install

Needs Python 3.8+ and git. No other packages.

```bash
./install.sh            # or: pip install .
onekey --version
```

**Termux (Android):** `pkg install python git`, then the same commands. For finish notifications: install the Termux:API app and `pkg install termux-api`.

## 2. Connect a model (pick one)

**A. A hosted model with one key** (Anthropic, OpenAI, Google, Groq, OpenRouter, xAI, Mistral, DeepSeek...):

```bash
onekey setup                  # paste the key at the hidden prompt; the provider is detected from it
onekey doctor --ping          # sends one tiny request to prove it works
```

No file wanted? `export ONEKEY_API_KEY="your-key"` instead (and `onekey setup --no-store-key` to remember only the provider). How the key is found and protected: [docs/ONE-KEY.md](docs/ONE-KEY.md).

**B. A local model, no key at all** (Ollama, LM Studio, llama.cpp, vLLM):

```bash
ollama pull qwen2.5-coder             # example; start the server first
onekey setup --provider ollama
onekey models                         # lists what the server has
onekey --context 32000                # tell it your model's real context window
```

Models without tool-calling support are handled automatically (tools are used through text). Switch any time: `onekey --model ollama/qwen2.5-coder:7b`.

**C. Claude Code as the engine:** install and log in to it, then add `--backend claude` to any command (section 7).

## 3. Your first session

```bash
cd ~/my-project
onekey
```

Describe a task in plain words, for example `fix the crash when the input file is empty`. onekey shows a task analysis (type, size, risk), works on its own
with streamed output, runs your tests, and ends with a summary and a diff. Type `/help` for commands, `/undo` to revert the last task's file changes, `/exit` to leave.

One-shot form: `onekey run "add input validation to app.py"`.

## 4. Everyday workflows

| I want to | Do this |
| --- | --- |
| Plan before changing anything | `onekey run --agent plan "add a login page"` (or `/plan` in the session) |
| See what a task will look like | `onekey analyze "migrate to postgres"` (nothing is sent) |
| Review code safely | `onekey do review src/` (read-only) |
| Ready-made jobs | `onekey tasks` lists them: fix-bugs, add-tests, refactor, document, review, explain, audit-deps, scaffold |
| Continue yesterday's work | `onekey -c` or `onekey run -c "now add tests"`; `onekey sessions` then `--resume ID` |
| Undo | `/undo` in the session, or `onekey undo` later |
| Confirm every change | `--mode ask` (or `/mode ask`) |
| Stop a running task | Ctrl-C (the session stays usable) |

## 5. Let it learn how you work

After substantial tasks, onekey saves short facts (your preferences, the exact test command) and repeatable procedures (skills). They load automatically next time.

```bash
onekey memory                          # everything remembered (plain Markdown files)
onekey memory add "Prefers pytest and 4-space indents"
onekey memory forget pytest
onekey skills                          # learned skills with usage; `skills show NAME`, `skills review`, `skills archive NAME`
onekey search "rsync deploy"           # search every past session
```

Control it with `--learn auto|ask|off` (or `/learn ask`). **Use `ask` or `off` in repositories you do not trust.**

## 6. Teach it your project

```bash
onekey init                            # writes AGENTS.md: build/test commands, layout, conventions
```

Put rules in `~/.config/onekey/config.json`:

```json
{
  "permissions": [
    {"tool": "run",   "pattern": "git status*",       "action": "allow"},
    {"tool": "run",   "pattern": "python -m pytest*", "action": "allow"},
    {"tool": "write", "pattern": "*.env",             "action": "deny"}
  ]
}
```

Extras: custom agents in `.onekey/agents/*.md`, custom slash commands in `.onekey/commands/*.md` (use `$ARGUMENTS`), skills in `.onekey/skills/NAME/SKILL.md`,
external tool servers with `onekey mcp add NAME COMMAND [ARGS]`, separate setups with `ONEKEY_PROFILE=work`.

## 7. Use another agent as the engine (Claude Code, Goose, OpenCode, Hermes, your own)

```bash
onekey run --backend claude "refactor the parser and run the tests"
onekey run --backend claude --max-turns 20 --max-budget-usd 2 "..."
```

onekey injects your memory and skills, renders Claude Code's activity in its own UI, and learns from the result. `onekey doctor` shows whether `claude` is installed and logged in.
Unattended runs can only use pre-approved shell commands; add more with permission rules, or `--claude-permission bypassPermissions` at your own risk.

Add `--backend NAME` to `run`, `do` or `bg`: `claude`, `goose`, `opencode`, `hermes`, `engine`, or `builtin` (onekey's own agent, the default).
See what you have with `onekey harness list`; if one is missing, `onekey harness install NAME` prints how to get it (onekey never runs installers for you).

```bash
onekey run --backend goose "add input validation"         # your one key is handed to Goose; it never prompts
onekey run --backend claude,builtin "fix the bug"         # fallback chain: builtin runs if claude is missing or fails
onekey run --backend auto "refactor the parser"           # picks by task and availability, the rest are fallbacks
```

**Goose.** Install the CLI with the project's installer (`curl -fsSL https://github.com/aaif-goose/goose/releases/download/stable/download_cli.sh | bash`),
or clone it onto your machine with `onekey goose install --clone` (add `--build` to compile it; needs Rust, slow). Check with `onekey goose status`.
Your key works for Anthropic, OpenAI, Google, OpenRouter, xAI and Ollama; for other providers run `goose configure` once and use `--backend goose` without a key.
To give onekey's *own* agent Goose's tools too: `onekey goose tools` (adds the `computercontroller` server; `--all` for all four, `--remove` to undo).

**Add any other CLI agent** with a few lines in `~/.config/onekey/config.json`:

```json
{"backends": {"aider": {"command": ["aider", "--yes-always", "--message", "{prompt}"]}},
 "routing":  [{"match": "review|audit", "backend": "claude"}]}
```

then `onekey run --backend aider "..."`. Read-only requests are enforced for `builtin`, `claude` and `opencode`; for the others they are requested in the prompt, and onekey warns if files changed anyway.

## 8. Race agents, or chain them

```bash
onekey harness compare "add input validation" --backends builtin,claude,goose   # each works on its own git branch, in parallel
onekey harness pick JOBID                    # merge the one you like (--discard-others deletes the rest)

onekey harness pipeline "add a /health endpoint" --planner claude --builder builtin --reviewer goose
onekey merge BUILDJOBID                      # plan (read-only) -> build (own branch) -> review (read-only); then you decide
```

Both need a git repository with at least one commit. `onekey result JOBID` shows what each attempt did.

## 9. The Code With AI terminal UI

```bash
onekey tui                     # opens it in this folder, already connected with your key
onekey tui --start editor      # or ai-only, or menu (its own start menu)
```

Inside onekey's session, `/tui` opens it and brings you back when you leave. The first time, onekey asks before installing the Python packages it needs
(`requests`, `pygments`, `prompt_toolkit`, `flask`, `pyTelegramBotAPI`); `--install-deps` says yes in advance. The key is not saved into its config file.
From inside the TUI you can still run onekey with its `!` terminal passthrough, for example `!onekey run "..."`.

## 10. Run tasks in the background

```bash
onekey bg --worktree --name docs "write API docs for src/"      # its own git branch; your folder stays untouched
onekey bg --backend claude --worktree "add unit tests for utils"   # several at once is fine
onekey jobs                    # status of all jobs
onekey logs docs -f            # follow live (Ctrl-C stops following, not the job)
onekey wait docs               # block until done, then show the result
onekey merge docs --cleanup    # review with `onekey result docs` first, then merge into your branch
onekey stop docs               # or: onekey rm docs --force
```

Background jobs never wait for approval, so risky-looking tasks are refused unless you add `--yes`. You get a notification when a job finishes.

## 11. Safety checklist

- Commit before long autonomous runs (or use `--worktree`). onekey is a guard-railed agent, **not a sandbox**.
- Use a key with a spend limit; the agent's commands run without your key in their environment.
- Keep `--mode ask` for unfamiliar code. Review diffs before merging.
- With a hosted model, the files the agent reads are sent to that provider. With a local model, nothing leaves your machine.

## 12. Troubleshooting

| Message or symptom | Fix |
| --- | --- |
| `No API key found` | `onekey setup`, or `export ONEKEY_API_KEY=...`, or use `--provider ollama` |
| `network error ... is the local server running?` | Start Ollama / LM Studio / llama.cpp, then `onekey models` |
| `no models found on ...` | Pull or load a model first (`ollama pull qwen2.5-coder`) |
| `this model has no native tool support` | Normal: it keeps working through text tools. Larger models do better |
| It forgets things / compresses constantly | Set `--context` to the model's real window |
| `refusing to send an API key over plain http` | Use https, or a private-network address |
| A job shows `failed` | `onekey logs ID` shows why; `onekey result ID` shows the error |
| `Claude Code ... is not installed` | Install it, or set `ONEKEY_CLAUDE_BIN=/path/to/claude` |
| `goose is not installed` | `onekey harness install goose`, or `onekey goose install --clone --build`; or set `ONEKEY_GOOSE_BIN` |
| `the goose backend cannot be configured from a 'X' key` | Goose is wired for Anthropic, OpenAI, Google, OpenRouter, xAI, Ollama. Use `goose configure`, or another backend |
| `goose cannot use onekey's ask mode` | Goose's approval prompts need its own UI. Use `--mode auto` or `--mode readonly` |
| `unknown backend 'X'` | `onekey harness list`; add your own under `"backends"` in the config |
| `Code With AI needs: ...` | Run the pip command it prints, or `onekey tui --install-deps` |
| TUI asks for a provider and key itself | No key is configured: `onekey setup` (or export `ONEKEY_API_KEY`) |
| `--worktree needs a git repository with at least one commit` | `git init && git add -A && git commit -m init` |
| Output has no colour | Normal when piped or `NO_COLOR` is set; add colour back with a real terminal |

## 13. Cheat sheet

```
onekey                          interactive session            onekey run "task"        one task
onekey setup | doctor --ping    connect and test               onekey models            list models (local servers too)
onekey analyze "task"           preview, sends nothing         onekey do review src/    ready-made tasks
onekey init                     write AGENTS.md                onekey undo              revert last task
onekey memory | skills | sessions | search      what it learned and what happened before
onekey bg | jobs | logs | wait | result | merge | stop | rm     background work
onekey harness list | install | compare | pipeline | pick           all your agents, side by side
onekey goose status | install --clone [--build] | tools            Goose, and its tools for onekey's own agent
onekey tui [--start chat|editor|ai-only|menu]                      the bundled Code With AI terminal UI
flags: --agent plan  --mode ask|readonly  --learn ask|off  --backend claude|goose|auto|a,b  --model provider/model  --context N  --dry-run  -c
```
