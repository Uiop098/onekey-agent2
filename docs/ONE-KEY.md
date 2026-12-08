# The one-key design

onekey needs **one API key** for any hosted model, and **no key at all** for local models. Everything else (provider, endpoint, model, context window) is worked out for you.

## Give it the key (three ways)

```bash
onekey setup                       # 1. paste it once (hidden prompt); saved to ~/.config/onekey/config.json (mode 0600)
export ONEKEY_API_KEY="your-key"   # 2. or keep it only in the environment (nothing written to disk)
export ANTHROPIC_API_KEY=...       # 3. or use the provider's own variable; an existing one just works
```

`onekey setup --no-store-key` remembers the provider and model but never writes the key. Check it any time with `onekey doctor --ping` (one tiny request).

## How the provider is detected

| Key starts with | Provider | Notes |
| --- | --- | --- |
| `sk-ant-` | Anthropic | |
| `sk-or-` | OpenRouter | |
| `gsk_` | Groq | |
| `AIza` | Google (Gemini) | |
| `xai-` | xAI | |
| `csk-` | Cerebras | |
| `sk-` (anything else) | OpenAI | generic prefix: never overrides a provider you configured |
| no distinctive prefix | not detected | Mistral, DeepSeek, Together, Fireworks...: add `--provider mistral` once (`onekey setup --provider mistral`) |

A distinctive prefix beats a stale configured provider, so a key is never sent to the wrong company. A key saved in the config file is only ever used for the provider it was saved with.

## What gets picked up, in order

1. `ONEKEY_API_KEYS=key1,key2,...` (a pool; see below)
2. `ONEKEY_API_KEY`
3. the provider's own variable, for the provider you chose with `--provider`, `ONEKEY_PROVIDER`, a `provider/model` name, or the config
4. if you chose no provider: the first hosted provider whose own variable is set
5. the key saved in the config file

| Provider | Its own variable | Provider | Its own variable |
| --- | --- | --- | --- |
| anthropic | `ANTHROPIC_API_KEY` | mistral | `MISTRAL_API_KEY` |
| openai | `OPENAI_API_KEY` | deepseek | `DEEPSEEK_API_KEY` |
| google | `GOOGLE_API_KEY` | together | `TOGETHER_API_KEY` |
| groq | `GROQ_API_KEY` | fireworks | `FIREWORKS_API_KEY` |
| openrouter | `OPENROUTER_API_KEY` | cerebras | `CEREBRAS_API_KEY` |
| xai | `XAI_API_KEY` | custom provider | `<NAME>_API_KEY`, or the `key_env` you set |

## Model and endpoint

The provider decides the endpoint and a default model (override with `--model`, or write `provider/model`, for example `openrouter/anthropic/claude-sonnet-4.5`).
The context window is a sensible default per provider; set `--context N` (or `"context"` in the config) when you know better, because conversation compression is based on it.
Anything OpenAI-compatible works with `--base-url http://host:port/v1` or a `providers` entry in the config.

## No key needed: local models

```bash
onekey setup --provider ollama      # also: lmstudio, llamacpp, vllm
onekey models                       # asks the server what it has; onekey picks one (it prefers a "coder" model)
```

No key is sent. Models without native tool calling are detected automatically and driven through text-based tools.

## Several keys: rotation

`ONEKEY_API_KEYS="keyA,keyB"` makes onekey switch to the next key when one is rate-limited (429) or rejected (401/403), then carry on.

## Where the key goes, and where it does not

| Place | What happens |
| --- | --- |
| Provider request | Sent in the standard header (`x-api-key` for Anthropic, `Authorization: Bearer` for OpenAI-style APIs), over https. A plain `http://` endpoint on a public host is **refused** while a key is set (private networks and localhost are fine). |
| Error messages and logs | The key is redacted from provider errors; `doctor`, `config` and dry runs show only `sk-a...yz`. |
| Commands the agent runs | Run with every secret-looking variable removed (`*_API_KEY`, `*_TOKEN`, `*_SECRET`, `*PASSWORD*`, `ONEKEY_*`), so the agent cannot read the key. |
| MCP tool servers | Same scrubbed environment, plus only the variables you list for that server. |
| Claude Code backend | Scrubbed environment, plus `ANTHROPIC_API_KEY` (if you have one) and Claude Code's own login variables. |
| Goose backend | The key goes in the provider's own variable (for example `ANTHROPIC_API_KEY`) with `GOOSE_PROVIDER`, `GOOSE_MODEL`, `GOOSE_MODE` and `GOOSE_DISABLE_KEYRING=1`, so Goose never prompts or uses the system keychain. Not on the command line. |
| Goose tool servers | `goose mcp ...` servers started by onekey get the scrubbed MCP environment, so they do not see your key. |
| Code With AI TUI | The key goes to the TUI's runner in the environment, is removed from it before the TUI starts, and is set only under that provider's own variable. It is **not written to the TUI's config file**, and a plain `http://` endpoint on a public host is refused. |
| `opencode` / `hermes` backends | Receive the provider's own variable so they can authenticate. |
| Background jobs | Run as you, with your environment; the log never contains the key. |
| Memory and skills | Refuse anything that looks like a secret, so a key cannot be "learned". |
| Git | `config.json` is in `.gitignore`. Never commit it. |

## Change or remove the key

```bash
onekey setup --key NEWKEY          # replace (prefer the hidden prompt; --key is visible in shell history)
onekey config                      # shows the settings with the key masked
rm ~/.config/onekey/config.json    # forget everything saved
```

## One key, many agents

The same key (and provider and model) configures every backend, so you do not set anything up per tool:
Claude Code, Goose, OpenCode, Hermes, custom agents and the bundled TUI each receive it the way that tool expects it, and only for the run.
Which providers each can use from one key:

| Backend | Providers it can be configured for from your key |
| --- | --- |
| built-in agent | all of them, hosted and local |
| Claude Code | Anthropic (or its own login) |
| Goose | Anthropic, OpenAI, Google, OpenRouter, xAI, Ollama (others: `goose configure`) |
| OpenCode | any provider it knows, named as `provider/model` |
| Hermes, custom agents | the provider's own variable is passed; the tool decides what to do with it |
| Code With AI TUI | Anthropic, OpenAI, Groq, Gemini, OpenRouter, Together, Mistral, Cerebras natively; anything OpenAI-compatible through its custom provider |

## Troubleshooting

| Message | Meaning and fix |
| --- | --- |
| `No API key found` | Nothing matched the list above. `onekey setup`, or export one of the variables. |
| `Could not tell which provider this key belongs to` | No distinctive prefix. Add `--provider NAME`. |
| `No API key found for 'NAME'` | A provider is chosen but its key is missing (a key saved for another provider is deliberately not reused). |
| `HTTP 401 from provider` | The provider rejected the key. Wrong provider? Run `onekey doctor` to see which one was picked. |
| `refusing to send an API key over plain http` | Use an https endpoint, or a private-network address. |
