"""Providers (hosted and local), model specs, and the "one key" resolution logic."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from typing import Mapping, Optional, Tuple


@dataclass(frozen=True)
class Provider:
    id: str
    protocol: str = "openai"          # "openai" (chat/completions) or "anthropic" (messages)
    base_url: str = ""
    key_env: str = ""
    default_model: Optional[str] = None
    keyless: bool = False
    context: int = 128_000
    local: bool = False


def _p(*a, **k) -> Provider:
    return Provider(*a, **k)


PROVIDERS = {
    p.id: p
    for p in (
        _p("anthropic", "anthropic", "https://api.anthropic.com", "ANTHROPIC_API_KEY", "claude-sonnet-4-6", context=200_000),
        _p("openai", "openai", "https://api.openai.com/v1", "OPENAI_API_KEY", "gpt-4o"),
        _p("google", "openai", "https://generativelanguage.googleapis.com/v1beta/openai", "GOOGLE_API_KEY", "gemini-2.5-pro", context=1_000_000),
        _p("groq", "openai", "https://api.groq.com/openai/v1", "GROQ_API_KEY", "llama-3.3-70b-versatile"),
        _p("openrouter", "openai", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "anthropic/claude-sonnet-4.5"),
        _p("xai", "openai", "https://api.x.ai/v1", "XAI_API_KEY", "grok-3"),
        _p("mistral", "openai", "https://api.mistral.ai/v1", "MISTRAL_API_KEY", "mistral-large-latest"),
        _p("deepseek", "openai", "https://api.deepseek.com/v1", "DEEPSEEK_API_KEY", "deepseek-chat", context=64_000),
        _p("together", "openai", "https://api.together.xyz/v1", "TOGETHER_API_KEY", None),
        _p("fireworks", "openai", "https://api.fireworks.ai/inference/v1", "FIREWORKS_API_KEY", None),
        _p("cerebras", "openai", "https://api.cerebras.ai/v1", "CEREBRAS_API_KEY", None),
        # local servers: no key needed, the model is discovered from the server
        _p("ollama", "openai", "http://localhost:11434/v1", "OLLAMA_API_KEY", None, True, 16_000, True),
        _p("lmstudio", "openai", "http://localhost:1234/v1", "LMSTUDIO_API_KEY", None, True, 16_000, True),
        _p("llamacpp", "openai", "http://localhost:8080/v1", "LLAMACPP_API_KEY", None, True, 16_000, True),
        _p("vllm", "openai", "http://localhost:8000/v1", "VLLM_API_KEY", None, True, 16_000, True),
    )
}
# Hosted providers whose key is picked up automatically from their own variable.
AUTO_KEY_PROVIDERS = [p for p in PROVIDERS.values() if not p.local]

_PREFIXES = (
    ("sk-ant-", "anthropic"),
    ("sk-or-", "openrouter"),
    ("gsk_", "groq"),
    ("AIza", "google"),
    ("xai-", "xai"),
    ("csk-", "cerebras"),
    ("sk-", "openai"),
)


class KeyResolutionError(Exception):
    """Raised when no usable key / provider / model can be resolved."""


@dataclass(frozen=True)
class Credentials:
    provider: str
    key_env: str
    api_key: str
    model: str
    source: str
    protocol: str = "openai"
    base_url: str = ""
    context: int = 128_000
    keys: Tuple[str, ...] = ()
    local: bool = False

    @property
    def needs_model(self) -> bool:
        return not self.model


def detect_provider(key: str) -> Optional[str]:
    for prefix, provider in _PREFIXES:
        if key.startswith(prefix):
            return provider
    return None


def custom_providers(cfg: Mapping) -> dict:
    out = {}
    for name, spec in (cfg.get("providers") or {}).items():
        if not isinstance(spec, dict):
            continue
        out[name] = Provider(
            id=name,
            protocol=spec.get("protocol", "openai") if spec.get("protocol") in ("openai", "anthropic") else "openai",
            base_url=str(spec.get("base_url", "")),
            key_env=str(spec.get("key_env") or name.upper().replace("-", "_") + "_API_KEY"),
            default_model=spec.get("default_model") or spec.get("model"),
            keyless=bool(spec.get("keyless", False)),
            context=int(spec.get("context", 32_000)),
            local=bool(spec.get("local", spec.get("keyless", False))),
        )
    return out


def all_providers(cfg: Mapping) -> dict:
    merged = dict(PROVIDERS)
    merged.update(custom_providers(cfg))
    return merged


def get_provider(provider_id: str, cfg: Optional[Mapping] = None) -> Provider:
    table = all_providers(cfg or {})
    if provider_id in table:
        return table[provider_id]
    env = provider_id.upper().replace("-", "_").replace(".", "_") + "_API_KEY"
    return Provider(provider_id, "openai", "", env, None)


def split_model_spec(spec: Optional[str], known) -> Tuple[Optional[str], Optional[str]]:
    """'ollama/qwen2.5-coder' -> ('ollama', 'qwen2.5-coder'). Plain names pass through."""
    if not spec:
        return None, None
    head, sep, rest = spec.partition("/")
    if sep and head in known:
        return head, rest
    return None, spec


def context_for(provider: Provider, model: str, override: Optional[int] = None) -> int:
    if override:
        return int(override)
    if provider.local or provider.id not in PROVIDERS:
        return provider.context
    low = (model or "").lower()
    if "gemini" in low:
        return 1_000_000
    if "claude" in low:
        return 200_000
    return provider.context


def resolve(
    cfg: Mapping,
    env: Optional[Mapping[str, str]] = None,
    provider_override: Optional[str] = None,
    model_override: Optional[str] = None,
    base_url_override: Optional[str] = None,
    context_override: Optional[int] = None,
) -> Credentials:
    """Work out provider, key, endpoint and model.

    Key order: ONEKEY_API_KEY, the provider's own variable, any hosted provider's
    variable, then the config file. Local providers need no key at all.
    """
    env = os.environ if env is None else env
    table = all_providers(cfg)

    from_cfg = not (model_override or env.get("ONEKEY_MODEL"))
    model_spec = model_override or env.get("ONEKEY_MODEL") or cfg.get("model")
    spec_provider, spec_model = split_model_spec(model_spec, table)
    explicit = provider_override or env.get("ONEKEY_PROVIDER") or None
    cfg_provider = cfg.get("provider") or None
    base_url = base_url_override or env.get("ONEKEY_BASE_URL") or cfg.get("base_url") or None
    pool = tuple(k.strip() for k in env.get("ONEKEY_API_KEYS", "").split(",") if k.strip())

    wanted = explicit or spec_provider or cfg_provider
    key = source = None
    provider = wanted

    if pool:
        key, source = pool[0], "ONEKEY_API_KEYS"
    elif env.get("ONEKEY_API_KEY"):
        key, source = env["ONEKEY_API_KEY"], "ONEKEY_API_KEY"
    if key is None and wanted:
        var = get_provider(wanted, cfg).key_env
        if var and env.get(var):
            key, source = env[var], var
    if key is None and not wanted:
        for p in AUTO_KEY_PROVIDERS:
            if env.get(p.key_env):
                key, source, provider = env[p.key_env], p.key_env, p.id
                break
    if key is None and cfg.get("api_key") and (not wanted or wanted == cfg_provider or not cfg_provider):
        key, source = cfg["api_key"], "config file"

    if key and source in ("ONEKEY_API_KEY", "ONEKEY_API_KEYS") and not (explicit or spec_provider):
        detected = detect_provider(key)
        # A distinctive prefix (sk-ant-, gsk_, ...) wins over a stale configured provider, so a key is never
        # sent to the wrong company. The generic "sk-" prefix is ambiguous, so it never overrides.
        if detected and detected != "openai" and detected != cfg_provider:
            provider = detected
        elif cfg_provider is None:
            provider = detected
    if provider is None and key:
        provider = detect_provider(key) or cfg_provider
    if provider is None and base_url:
        provider = "custom"
    if provider is None:
        if key is None:
            raise KeyResolutionError(
                "No API key found. Run `onekey setup`, export ONEKEY_API_KEY, "
                "or use a local model: `onekey --provider ollama`."
            )
        raise KeyResolutionError(
            "Could not tell which provider this key belongs to. "
            "Pass --provider (for example --provider anthropic)."
        )

    info = get_provider(provider, cfg)
    if provider == "custom" and not info.base_url:
        info = replace(info, key_env="ONEKEY_API_KEY", keyless=True)
    if key is None and not (info.keyless or info.local):
        raise KeyResolutionError(
            f"No API key found for '{provider}'. Run `onekey setup`, or export "
            f"ONEKEY_API_KEY / {info.key_env}."
        )

    model = None
    saved_for_other = from_cfg and not spec_provider and cfg_provider not in (None, provider)
    if spec_model and (spec_provider in (None, provider)) and not saved_for_other:
        model = spec_model
    model = model or info.default_model or ""
    if not model and not (info.local or info.keyless or provider == "custom"):
        raise KeyResolutionError(f"No default model known for provider '{provider}'. Pass --model.")

    url = base_url or info.base_url
    ctx_cfg = context_override or cfg.get("context")
    return Credentials(
        provider=provider,
        key_env=info.key_env,
        api_key=key or "",
        model=model,
        source=source or "no key needed",
        protocol=info.protocol,
        base_url=url,
        context=context_for(info, model, ctx_cfg),
        keys=pool or ((key,) if key else ()),
        local=info.local or info.keyless,
    )
