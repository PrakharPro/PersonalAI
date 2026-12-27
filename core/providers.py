from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import logging
import os
import time
from typing import Any, Final

import httpx

logger = logging.getLogger(__name__)

ALL_CLOUD_PROVIDERS: Final[tuple[str, ...]] = (
    "nvidia",
    "deepseek",
    "gemini",
    "anthropic",
    "openai",
    "openrouter",
    "custom",
)
CLOUD_PROVIDERS: Final[tuple[str, ...]] = ALL_CLOUD_PROVIDERS

_RETRYABLE_STATUS_CODES: Final[frozenset[int]] = frozenset({429, 500, 502, 503, 504, 529})


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    id: str
    label: str
    default_base_url: str
    default_api_key_env: str
    models: tuple[str, ...]
    nano_model: str = ""
    fast_model: str = ""
    agent_model: str = ""
    deep_model: str = ""
    protocol: str = "openai_compat"  # "openai_compat" | "anthropic" | "ollama"


MODEL_LABELS: Final[dict[str, str]] = {
    "nvidia/nemotron-3.5-super-vl-120b-a12b": "Nemotron 3.5 Super VL 120B (NVIDIA Free)",
    "nvidia/nemotron-3.5-lightning-30b-a3b": "Nemotron 3.5 Lightning 30B (NVIDIA Free)",
    "gemini-flash-lite-latest": "Gemini Flash-Lite (Quick)",
    "gemini-4-helium": "Gemini 4 Helium",
    "gemini-4-neon": "Gemini 4 Neon",
    "gemini-4-carbon": "Gemini 4 Carbon",
    "deepseek-flash": "DeepSeek V4.1 Flash",
    "deepseek-v4-pro": "DeepSeek V4 Pro",
    "deepseek-chat": "DeepSeek Chat (V3)",
    "deepseek-reasoner": "DeepSeek Reasoner (R1)",
    "claude-3-5-haiku-latest": "Claude 3.5 Haiku (Quick)",
    "claude-sonnet-4-20250514": "Claude Sonnet 4",
    "claude-opus-4-20250514": "Claude Opus 4 (Deep)",
    "gpt-4.1-nano": "GPT-4.1 Nano (Ultra-Fast)",
    "gpt-4.1-mini": "GPT-4.1 Mini (Quick)",
    "gpt-4.1": "GPT-4.1",
    "o4-mini": "o4-mini (Deep Reasoning)",
    "google/gemini-2.5-flash-lite": "Gemini 2.5 Flash-Lite (OpenRouter)",
    "google/gemini-2.5-flash": "Gemini 2.5 Flash (OpenRouter)",
    "anthropic/claude-sonnet-4": "Claude Sonnet 4 (OpenRouter)",
    "anthropic/claude-opus-4": "Claude Opus 4 (OpenRouter)",
    "openai/gpt-4.1": "GPT-4.1 (OpenRouter)",
    "deepseek/deepseek-chat-v3-0324": "DeepSeek V3 (OpenRouter)",
}

PROVIDER_SPECS: Final[dict[str, ProviderSpec]] = {
    "nvidia": ProviderSpec(
        id="nvidia",
        label="NVIDIA NIM (Free)",
        default_base_url="https://integrate.api.nvidia.com/v1/chat/completions",
        default_api_key_env="NVIDIA_API_KEY",
        models=(
            "nvidia/nemotron-3.5-super-vl-120b-a12b",
            "nvidia/nemotron-3.5-lightning-30b-a3b",
        ),
        nano_model="nvidia/nemotron-3.5-super-vl-120b-a12b",
        fast_model="nvidia/nemotron-3.5-super-vl-120b-a12b",
        agent_model="nvidia/nemotron-3.5-super-vl-120b-a12b",
        deep_model="nvidia/nemotron-3.5-super-vl-120b-a12b",
    ),
    "gemini": ProviderSpec(
        id="gemini",
        label="Google Gemini",
        default_base_url="https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        default_api_key_env="GEMINI_API_KEY",
        models=("gemini-flash-lite-latest", "gemini-4-helium", "gemini-4-neon", "gemini-4-carbon"),
        nano_model="gemini-flash-lite-latest",
        fast_model="gemini-flash-lite-latest",
        agent_model="gemini-4-helium",
        deep_model="gemini-4-neon",
    ),
    "deepseek": ProviderSpec(
        id="deepseek",
        label="DeepSeek",
        default_base_url="https://api.deepseek.com/v1/chat/completions",
        default_api_key_env="DEEPSEEK_API_KEY",
        models=("deepseek-flash",),
        nano_model="deepseek-flash",
        fast_model="deepseek-flash",
        agent_model="deepseek-flash",
        deep_model="deepseek-flash",
    ),
    "anthropic": ProviderSpec(
        id="anthropic",
        label="Anthropic Claude",
        default_base_url="https://api.anthropic.com/v1/messages",
        default_api_key_env="ANTHROPIC_API_KEY",
        models=("claude-3-5-haiku-latest", "claude-sonnet-4-20250514", "claude-opus-4-20250514"),
        nano_model="claude-3-5-haiku-latest",
        fast_model="claude-3-5-haiku-latest",
        agent_model="claude-sonnet-4-20250514",
        deep_model="claude-opus-4-20250514",
        protocol="anthropic",
    ),
    "openai": ProviderSpec(
        id="openai",
        label="OpenAI",
        default_base_url="https://api.openai.com/v1/chat/completions",
        default_api_key_env="OPENAI_API_KEY",
        models=("gpt-4.1-nano", "gpt-4.1-mini", "gpt-4.1", "o4-mini"),
        nano_model="gpt-4.1-nano",
        fast_model="gpt-4.1-mini",
        agent_model="gpt-4.1",
        deep_model="o4-mini",
    ),
    "openrouter": ProviderSpec(
        id="openrouter",
        label="OpenRouter",
        default_base_url="https://openrouter.ai/api/v1/chat/completions",
        default_api_key_env="OPENROUTER_API_KEY",
        models=(
            "google/gemini-2.5-flash-lite",
            "google/gemini-2.5-flash",
            "anthropic/claude-sonnet-4",
            "anthropic/claude-opus-4",
            "openai/gpt-4.1",
            "deepseek/deepseek-chat-v3-0324",
        ),
        nano_model="google/gemini-2.5-flash-lite",
        fast_model="google/gemini-2.5-flash",
        agent_model="anthropic/claude-sonnet-4",
        deep_model="anthropic/claude-opus-4",
    ),
    "custom": ProviderSpec(
        id="custom",
        label="Custom OpenAI-Compatible",
        default_base_url="",
        default_api_key_env="CUSTOM_LLM_API_KEY",
        models=(),
        nano_model="",
    ),
    "ollama": ProviderSpec(
        id="ollama",
        label="Local Ollama",
        default_base_url="http://127.0.0.1:11434",
        default_api_key_env="",
        models=("phi4-mini",),
        nano_model="phi4-mini",
        fast_model="phi4-mini",
        agent_model="phi4-mini",
        deep_model="phi4-mini",
        protocol="ollama",
    ),
}


def normalize_model_name(provider: str, model: str) -> str:
    """Normalize provider model names, upgrading legacy DeepSeek V3/R1 aliases to deepseek-flash."""
    prov = str(provider or "").strip().lower()
    m = str(model or "").strip()
    if prov == "deepseek" and m.lower() in ("deepseek-flash", "deepseek-chat", "deepseek-reasoner"):
        return "deepseek-flash"
    return m


def _resolve_provider_keys(provider: str, brain_config: Any) -> list[str]:
    prov = str(provider or "").strip().lower()
    if prov == "nvidia":
        keys: list[str] = []
        env1 = str(getattr(brain_config, "nvidia_api_key_env", "NVIDIA_API_KEY") or "NVIDIA_API_KEY").strip()
        env2 = str(getattr(brain_config, "nvidia_secondary_api_key_env", "NVIDIA_API_KEY_2") or "").strip()
        for env_name in (env1, env2):
            if env_name:
                val = os.environ.get(env_name, "").strip()
                if val and val not in keys:
                    keys.append(val)
        extra_csv = os.environ.get("NVIDIA_API_KEYS", "").strip()
        if extra_csv:
            for part in extra_csv.split(","):
                clean = part.strip()
                if clean and clean not in keys:
                    keys.append(clean)
        return keys
    single = ""
    if prov == "gemini":
        env_name = str(getattr(brain_config, "gemini_api_key_env", "GEMINI_API_KEY") or "GEMINI_API_KEY")
        single = os.environ.get(env_name, "").strip()
    elif prov == "deepseek":
        env_name = str(getattr(brain_config, "api_key_env", "DEEPSEEK_API_KEY") or "DEEPSEEK_API_KEY")
        single = os.environ.get(env_name, "").strip()
    elif prov == "openrouter":
        env_name = str(getattr(brain_config, "openrouter_api_key_env", "OPENROUTER_API_KEY") or "OPENROUTER_API_KEY")
        single = os.environ.get(env_name, "").strip()
    elif prov == "openai":
        env_name = str(getattr(brain_config, "openai_api_key_env", "OPENAI_API_KEY") or "OPENAI_API_KEY")
        single = os.environ.get(env_name, "").strip()
    elif prov == "anthropic":
        env_name = str(getattr(brain_config, "anthropic_api_key_env", "ANTHROPIC_API_KEY") or "ANTHROPIC_API_KEY")
        single = os.environ.get(env_name, "").strip()
    elif prov == "custom":
        env_name = str(getattr(brain_config, "custom_api_key_env", "CUSTOM_LLM_API_KEY") or "CUSTOM_LLM_API_KEY")
        base_url = str(getattr(brain_config, "custom_base_url", "") or "").strip()
        single = os.environ.get(env_name, "").strip() or ("custom-local" if base_url else "")
    return [single] if single else []


def _resolve_provider_key(provider: str, brain_config: Any) -> str:
    keys = _resolve_provider_keys(provider, brain_config)
    return keys[0] if keys else ""


def resolve_provider_tier_model(
    provider: str,
    *,
    tier: str = "fast",
    brain_config: Any = None,
    persona_settings: Any = None,
    model_override: str | None = None,
) -> str:
    """Resolve optimal `fast`, `agent`, or `deep` model for any cloud provider."""
    prov = str(provider or "deepseek").strip().lower()
    if model_override and str(model_override).strip():
        return normalize_model_name(prov, str(model_override).strip())

    clean_tier = str(tier or "fast").strip().lower()
    eff_tier = clean_tier if clean_tier in ("nano", "fast", "agent", "deep") else "fast"
    spec = PROVIDER_SPECS.get(prov)

    if persona_settings is not None and eff_tier not in ("nano", "deep"):
        override = (
            str(getattr(persona_settings, "agent_model", "") or "").strip()
            if eff_tier == "agent"
            else str(getattr(persona_settings, "fast_model", "") or "").strip()
        )
        if override:
            ov_low = override.lower()
            is_nv_ov = "nemotron" in ov_low or ov_low.startswith("nvidia/")
            cross_mismatch = (
                (prov == "nvidia" and ("deepseek" in ov_low or "gemini" in ov_low or "claude" in ov_low or "gpt-" in ov_low))
                or (prov == "gemini" and ("deepseek" in ov_low or "claude" in ov_low or "gpt-" in ov_low or is_nv_ov))
                or (prov == "deepseek" and ("gemini" in ov_low or "claude" in ov_low or "gpt-" in ov_low or is_nv_ov))
                or (prov == "anthropic" and ("gemini" in ov_low or "deepseek" in ov_low or "gpt-" in ov_low or is_nv_ov))
                or (prov == "openai" and ("gemini" in ov_low or "deepseek" in ov_low or "claude" in ov_low or is_nv_ov))
            )
            if not cross_mismatch:
                return normalize_model_name(prov, override)

    if brain_config is not None:
        if eff_tier == "nano":
            if prov == "custom":
                return str(getattr(brain_config, "custom_nano_model", "") or getattr(brain_config, "custom_model", "") or "default").strip()
            if prov == "ollama":
                return str(getattr(brain_config, "ollama_model", "") or "phi4-mini").strip() or "phi4-mini"
            explicit_nano = str(getattr(brain_config, f"{prov}_nano_model", "") or "").strip()
            if explicit_nano:
                return normalize_model_name(prov, explicit_nano)
            if spec is not None and spec.nano_model:
                return normalize_model_name(prov, spec.nano_model)
        if prov == "nvidia":
            if eff_tier == "deep":
                return str(getattr(brain_config, "nvidia_deep_model", "") or spec.deep_model)
            if eff_tier == "agent":
                return str(getattr(brain_config, "nvidia_agent_model", "") or spec.agent_model)
            return str(getattr(brain_config, "nvidia_fast_model", "") or getattr(brain_config, "nvidia_model", "") or spec.fast_model)
        if prov == "gemini":
            if eff_tier == "deep":
                return str(getattr(brain_config, "gemini_deep_model", "") or spec.deep_model)
            if eff_tier == "agent":
                return str(getattr(brain_config, "gemini_agent_model", "") or spec.agent_model)
            return str(getattr(brain_config, "gemini_fast_model", "") or getattr(brain_config, "gemini_model", "") or spec.fast_model)
        if prov == "deepseek":
            if eff_tier == "deep":
                return normalize_model_name("deepseek", str(getattr(brain_config, "deepseek_deep_model", "") or spec.deep_model))
            if eff_tier == "agent":
                return normalize_model_name("deepseek", str(getattr(brain_config, "deepseek_agent_model", "") or spec.agent_model))
            return normalize_model_name(
                "deepseek",
                str(getattr(brain_config, "deepseek_fast_model", "") or getattr(brain_config, "deepseek_model", "") or spec.fast_model),
            )
        if prov in ("anthropic", "openai", "openrouter"):
            tier_attr = f"{prov}_{eff_tier}_model"
            explicit_tier_val = str(getattr(brain_config, tier_attr, "") or "").strip()
            if explicit_tier_val:
                return explicit_tier_val
            base_cfg_model = str(getattr(brain_config, f"{prov}_model", "") or "").strip()
            if eff_tier == "agent" and base_cfg_model:
                return base_cfg_model
            if spec is not None:
                if eff_tier == "deep" and spec.deep_model:
                    return spec.deep_model
                if eff_tier == "fast" and spec.fast_model:
                    return spec.fast_model
                if base_cfg_model:
                    return base_cfg_model
                return spec.agent_model or (spec.models[0] if spec.models else "")
        if prov == "custom":
            return str(getattr(brain_config, "custom_model", "") or "").strip() or "default"
        if prov == "ollama":
            return str(getattr(brain_config, "ollama_model", "") or "phi4-mini").strip() or "phi4-mini"

    if spec is not None:
        if eff_tier == "nano" and spec.nano_model:
            return spec.nano_model
        if eff_tier == "deep" and spec.deep_model:
            return spec.deep_model
        if eff_tier == "agent" and spec.agent_model:
            return spec.agent_model
        if spec.fast_model:
            return spec.fast_model
        if spec.models:
            return spec.models[0]
    return "deepseek-flash"


def list_provider_catalog(brain_config: Any, persona_settings: Any = None) -> list[dict[str, Any]]:
    """Return provider metadata, key-presence booleans (never secrets), 3-tier mappings, and model lists for the UI."""
    out: list[dict[str, Any]] = []
    for pid, spec in PROVIDER_SPECS.items():
        if pid == "ollama":
            base_url = str(getattr(brain_config, "ollama_base_url", spec.default_base_url) or spec.default_base_url)
            ol_model = str(getattr(brain_config, "ollama_model", "phi4-mini") or "phi4-mini")
            out.append(
                {
                    "id": pid,
                    "label": spec.label,
                    "protocol": spec.protocol,
                    "base_url": base_url,
                    "configured": True,
                    "models": [ol_model],
                    "tiers": {"nano": ol_model, "fast": ol_model, "agent": ol_model, "deep": ol_model},
                    "model_options": [{"id": ol_model, "label": ol_model, "tier": "local"}],
                }
            )
            continue

        if pid == "custom":
            base_url = str(getattr(brain_config, "custom_base_url", "") or "").strip()
            c_model = str(getattr(brain_config, "custom_model", "") or "").strip()
            eff_c = c_model or "default"
            out.append(
                {
                    "id": pid,
                    "label": spec.label,
                    "protocol": spec.protocol,
                    "base_url": base_url,
                    "configured": bool(base_url),
                    "models": [c_model] if c_model else [],
                    "tiers": {"nano": eff_c, "fast": eff_c, "agent": eff_c, "deep": eff_c},
                    "model_options": [{"id": c_model, "label": c_model, "tier": "agent"}] if c_model else [],
                }
            )
            continue

        keys = _resolve_provider_keys(pid, brain_config)
        key = keys[0] if keys else ""
        key_count = len(keys)
        models = list(spec.models)
        tiers = {
            "nano": resolve_provider_tier_model(pid, tier="nano", brain_config=brain_config, persona_settings=persona_settings),
            "fast": resolve_provider_tier_model(pid, tier="fast", brain_config=brain_config, persona_settings=persona_settings),
            "agent": resolve_provider_tier_model(pid, tier="agent", brain_config=brain_config, persona_settings=persona_settings),
            "deep": resolve_provider_tier_model(pid, tier="deep", brain_config=brain_config, persona_settings=persona_settings),
        }
        for tm in tiers.values():
            if tm and tm not in ("gemini-2.5-flash", "gemini-2.5-pro", "gemini-4-hydrogen") and tm not in models:
                models.append(tm)
        cfg_m = str(getattr(brain_config, f"{pid}_model", "") or "").strip()
        if cfg_m and cfg_m not in ("gemini-2.5-flash", "gemini-2.5-pro", "gemini-4-hydrogen") and cfg_m not in models:
            models.insert(0, normalize_model_name(pid, cfg_m))

        base_url = str(getattr(brain_config, f"{pid}_base_url", spec.default_base_url) or spec.default_base_url)
        model_options = []
        for m in models:
            if m == tiers["fast"]:
                m_tier = "quick"
            elif m == tiers["deep"]:
                m_tier = "deep"
            else:
                m_tier = "latest"
            model_options.append(
                {
                    "id": m,
                    "label": MODEL_LABELS.get(m, m),
                    "tier": m_tier,
                }
            )
        eff_label = (
            f"{spec.label} · {key_count} Keys ({key_count * 40} RPM)"
            if (pid == "nvidia" and key_count >= 2)
            else spec.label
        )
        out.append(
            {
                "id": pid,
                "label": eff_label,
                "protocol": spec.protocol,
                "base_url": base_url,
                "configured": bool(key),
                "key_count": key_count,
                "models": models,
                "tiers": tiers,
                "model_options": model_options,
            }
        )
    try:
        from core.cognition.agy_chat_bridge import (
            AGY_CHAT_MODELS,
            AGY_DEFAULT_CHAT_MODEL,
            is_agy_chat_available,
        )

        if is_agy_chat_available():
            out.append(
                {
                    "id": "agy",
                    "label": "Antigravity Agent (AGY CLI)",
                    "protocol": "agy_cli",
                    "base_url": "local://agy",
                    "configured": True,
                    "key_count": 1,
                    "models": [m[0] for m in AGY_CHAT_MODELS],
                    "tiers": {
                        "nano": "gemini-helium-medium",
                        "fast": "gemini-helium-medium",
                        "agent": AGY_DEFAULT_CHAT_MODEL,
                        "deep": "gemini-pro-orchestrator-neon",
                    },
                    "model_options": [
                        {"id": mid, "label": mlabel, "tier": mtier}
                        for mid, mlabel, mtier in AGY_CHAT_MODELS
                    ],
                }
            )
    except Exception:
        pass
    return out


def _compute_retry_delay(resp: httpx.Response | None, attempt: int, backoff_base_s: float) -> float:
    delay = max(0.01, float(backoff_base_s)) * (2**attempt)
    if resp is not None:
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                delay = max(0.01, min(10.0, float(retry_after)))
            except ValueError:
                pass
    return min(10.0, delay)


def _convert_openai_messages_to_anthropic(
    messages: Sequence[Mapping[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """Translate OpenAI-format messages into Anthropic Messages API (system_prompt, messages)."""
    sys_parts: list[str] = []
    out_msgs: list[dict[str, Any]] = []

    for msg in messages:
        role = str(msg.get("role", "user")).strip().lower()
        content = msg.get("content")
        if role == "system":
            if isinstance(content, str) and content.strip():
                sys_parts.append(content.strip())
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, Mapping) and part.get("type") == "text":
                        sys_parts.append(str(part.get("text", "")))
            continue

        if role == "tool":
            tc_id = str(msg.get("tool_call_id") or "tool_call")
            block = {
                "type": "tool_result",
                "tool_use_id": tc_id,
                "content": str(content or ""),
            }
            if out_msgs and out_msgs[-1]["role"] == "user" and isinstance(out_msgs[-1]["content"], list):
                out_msgs[-1]["content"].append(block)
            else:
                out_msgs.append({"role": "user", "content": [block]})
            continue

        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            if isinstance(content, str) and content.strip():
                blocks.append({"type": "text", "text": content})
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, Mapping) and part.get("type") == "text" and part.get("text"):
                        blocks.append({"type": "text", "text": str(part["text"])})
            for tc in (msg.get("tool_calls") or []):
                if not isinstance(tc, Mapping):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), Mapping) else {}
                raw_args = fn.get("arguments", "{}")
                try:
                    parsed_in = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args or {})
                except Exception:
                    parsed_in = {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(tc.get("id") or "toolu_0"),
                        "name": str(fn.get("name") or ""),
                        "input": parsed_in if isinstance(parsed_in, dict) else {},
                    }
                )
            if blocks:
                out_msgs.append({"role": "assistant", "content": blocks})
            continue

        # user message
        if isinstance(content, str):
            out_msgs.append({"role": "user", "content": content})
        elif isinstance(content, list):
            u_blocks: list[dict[str, Any]] = []
            for part in content:
                if not isinstance(part, Mapping):
                    continue
                ptype = part.get("type")
                if ptype == "text":
                    u_blocks.append({"type": "text", "text": str(part.get("text", ""))})
                elif ptype == "document":
                    src = part.get("source")
                    if isinstance(src, Mapping):
                        u_blocks.append({"type": "document", "source": dict(src)})
                elif ptype in ("image_url", "file"):
                    url = str(
                        (part.get("image_url") or {}).get("url")
                        or (part.get("file") or {}).get("file_data")
                        or ""
                    )
                    if url.startswith("data:") and ";base64," in url:
                        header, b64_data = url.split(";base64,", 1)
                        media_type = header[5:].strip().lower() or "image/jpeg"
                        if media_type == "application/pdf":
                            u_blocks.append(
                                {
                                    "type": "document",
                                    "source": {"type": "base64", "media_type": "application/pdf", "data": b64_data},
                                }
                            )
                        elif media_type.startswith("image/"):
                            u_blocks.append(
                                {
                                    "type": "image",
                                    "source": {"type": "base64", "media_type": media_type, "data": b64_data},
                                }
                            )
            out_msgs.append({"role": "user", "content": u_blocks or [{"type": "text", "text": ""}]})
        else:
            out_msgs.append({"role": "user", "content": str(content or "")})

    return "\n\n".join(sys_parts), out_msgs


def _convert_openai_tools_to_anthropic(
    tools: Sequence[Mapping[str, Any]] | None,
    *,
    enable_cache_control: bool = True,
) -> list[dict[str, Any]]:
    if not tools:
        return []
    out: list[dict[str, Any]] = []
    for t in tools:
        fn = t.get("function") if isinstance(t, Mapping) else None
        if not isinstance(fn, Mapping):
            continue
        out.append(
            {
                "name": str(fn.get("name") or ""),
                "description": str(fn.get("description") or ""),
                "input_schema": dict(fn.get("parameters") or {"type": "object", "properties": {}}),
            }
        )
    if out and enable_cache_control:
        out[-1]["cache_control"] = {"type": "ephemeral"}
    return out


def _anthropic_supports_thinking(model: str) -> bool:
    low = str(model or "").strip().lower()
    return any(tok in low for tok in ("claude-3-7", "claude-sonnet-4", "claude-opus-4", "claude-4"))


def _safe_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def _extract_non_stream_openai(data: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(data, Mapping):
        raise ValueError("Malformed non-object JSON payload from provider")
    choices = data.get("choices") or []
    first = choices[0] if choices and isinstance(choices[0], Mapping) else {}
    msg = first.get("message") if isinstance(first.get("message"), Mapping) else {}
    raw_content = msg.get("content")
    if isinstance(raw_content, list):
        content = "\n".join(
            str(p.get("text", ""))
            for p in raw_content
            if isinstance(p, Mapping) and p.get("type") == "text"
        )
    else:
        content = str(raw_content or "")
    tool_calls: list[dict[str, Any]] = []
    for idx, tc in enumerate(msg.get("tool_calls") or []):
        if not isinstance(tc, Mapping):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), Mapping) else {}
        args_val = fn.get("arguments", "{}")
        args_str = json.dumps(args_val, ensure_ascii=True) if isinstance(args_val, Mapping) else str(args_val or "{}")
        entry: dict[str, Any] = {
            "id": str(tc.get("id") or f"call_{idx}"),
            "type": str(tc.get("type") or "function"),
            "function": {"name": str(fn.get("name") or "").strip(), "arguments": args_str},
        }
        if isinstance(tc.get("extra_content"), Mapping):
            entry["extra_content"] = dict(tc["extra_content"])
        tool_calls.append(entry)
    usage = data.get("usage") if isinstance(data.get("usage"), Mapping) else {}
    p_tok = _safe_int(usage.get("prompt_tokens", 0))
    c_tok = _safe_int(usage.get("completion_tokens", 0))
    hit = usage.get("prompt_cache_hit_tokens")
    if hit is None and isinstance(usage.get("prompt_tokens_details"), Mapping):
        hit = usage["prompt_tokens_details"].get("cached_tokens", 0)
    return {
        "type": "done",
        "content": content,
        "tool_calls": tool_calls,
        "reasoning_content": str(msg["reasoning_content"]) if msg.get("reasoning_content") is not None else None,
        "finish_reason": str(first.get("finish_reason") or "stop"),
        "usage": (p_tok, c_tok, _safe_int(hit)),
    }


async def stream_openai_compat(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
    timeout_s: float,
    provider: str = "openai",
    stream: bool = True,
    max_retries: int = 2,
    backoff_base_s: float = 0.4,
    sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    on_attempt: Callable[[], None] | None = None,
    on_retry: Callable[[], None] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Stream SSE chunks (or execute non-stream POST) against an OpenAI-compatible endpoint with 429/5xx backoff."""
    req_payload = dict(payload)
    prov_low = str(provider or "").strip().lower()
    if stream:
        req_payload["stream"] = True
        if prov_low in ("nvidia", "openai", "openrouter", "deepseek") and "stream_options" not in req_payload:
            req_payload["stream_options"] = {"include_usage": True}

    eff_retries = max(0, int(max_retries))
    attempt = 0
    while True:
        if callable(on_attempt):
            on_attempt()
        if not stream:
            try:
                resp = await client.post(
                    base_url,
                    headers=dict(headers),
                    json=req_payload,
                    timeout=timeout_s,
                )
            except (httpx.TimeoutException, httpx.TransportError):
                if attempt < eff_retries:
                    delay = _compute_retry_delay(None, attempt, backoff_base_s)
                    attempt += 1
                    if callable(on_retry):
                        on_retry()
                    await sleep_fn(delay)
                    continue
                raise

            if resp.status_code in (400, 422) and "response_format" in req_payload:
                err_txt_ns = resp.text.lower()
                if "response_format" in err_txt_ns or prov_low == "nvidia":
                    req_payload.pop("response_format", None)
                    continue

            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < eff_retries:
                delay = _compute_retry_delay(resp, attempt, backoff_base_s)
                attempt += 1
                if callable(on_retry):
                    on_retry()
                await sleep_fn(delay)
                continue
            resp.raise_for_status()
            data = resp.json()
            done_evt = _extract_non_stream_openai(data)
            if done_evt.get("reasoning_content"):
                yield {"type": "reasoning_delta", "delta": str(done_evt["reasoning_content"])}
            if done_evt["content"]:
                yield {"type": "text_delta", "delta": done_evt["content"]}
            yield done_evt
            return

        try:
            async with client.stream(
                "POST",
                base_url,
                headers=dict(headers),
                json=req_payload,
                timeout=timeout_s,
            ) as resp:
                if resp.status_code in (400, 422) and ("stream_options" in req_payload or "response_format" in req_payload):
                    err_bytes = await resp.aread()
                    err_txt = err_bytes.decode("utf-8", errors="replace").lower()
                    if "stream_options" in req_payload and "stream_options" in err_txt:
                        req_payload.pop("stream_options", None)
                        continue
                    if "response_format" in req_payload and ("response_format" in err_txt or prov_low == "nvidia"):
                        req_payload.pop("response_format", None)
                        continue
                    resp.raise_for_status()

                if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < eff_retries:
                    await resp.aread()
                    delay = _compute_retry_delay(resp, attempt, backoff_base_s)
                    attempt += 1
                    if callable(on_retry):
                        on_retry()
                    await sleep_fn(delay)
                    continue

                if resp.status_code >= 400:
                    await resp.aread()
                    resp.raise_for_status()

                ctype = str(resp.headers.get("content-type", "")).lower()
                if "text/event-stream" not in ctype:
                    raw_bytes = await resp.aread()
                    data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                    done_evt = _extract_non_stream_openai(data)
                    if done_evt.get("reasoning_content"):
                        yield {"type": "reasoning_delta", "delta": str(done_evt["reasoning_content"])}
                    if done_evt["content"]:
                        yield {"type": "text_delta", "delta": done_evt["content"]}
                    yield done_evt
                    return

                content_parts: list[str] = []
                reasoning_parts: list[str] = []
                tc_acc: dict[int, dict[str, Any]] = {}
                finish_reason = "stop"
                usage_tuple = (0, 0, 0)
                stall_timeout_s = max(0.05, float(timeout_s or 60.0))
                last_progress = time.monotonic()
                line_iter = resp.aiter_lines().__aiter__()

                while True:
                    rem = stall_timeout_s - (time.monotonic() - last_progress)
                    if rem <= 0.0:
                        raise httpx.ReadTimeout("SSE stream stalled without content progress")
                    try:
                        raw_line = await asyncio.wait_for(line_iter.__anext__(), timeout=rem)
                    except StopAsyncIteration:
                        break
                    except TimeoutError as exc:
                        raise httpx.ReadTimeout("SSE stream stalled without content progress") from exc

                    line = raw_line.strip()
                    if not line or line.startswith(":"):
                        continue
                    if line.startswith("data:"):
                        data_str = line[5:].strip()
                    else:
                        continue
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(chunk, Mapping):
                        continue

                    usage = chunk.get("usage")
                    if isinstance(usage, Mapping):
                        p_tok = int(usage.get("prompt_tokens", 0) or 0)
                        c_tok = int(usage.get("completion_tokens", 0) or 0)
                        hit = usage.get("prompt_cache_hit_tokens")
                        if hit is None and isinstance(usage.get("prompt_tokens_details"), Mapping):
                            hit = usage["prompt_tokens_details"].get("cached_tokens", 0)
                        usage_tuple = (p_tok, c_tok, int(hit or 0))

                    choices = chunk.get("choices")
                    if not isinstance(choices, list) or not choices:
                        continue
                    c0 = choices[0]
                    if not isinstance(c0, Mapping):
                        continue
                    if c0.get("finish_reason"):
                        finish_reason = str(c0["finish_reason"])
                    delta = c0.get("delta")
                    if not isinstance(delta, Mapping):
                        continue

                    r_chunk = delta.get("reasoning_content") or delta.get("reasoning")
                    if isinstance(r_chunk, str) and r_chunk:
                        last_progress = time.monotonic()
                        reasoning_parts.append(r_chunk)
                        yield {"type": "reasoning_delta", "delta": r_chunk}

                    t_chunk = delta.get("content")
                    if isinstance(t_chunk, str) and t_chunk:
                        last_progress = time.monotonic()
                        content_parts.append(t_chunk)
                        yield {"type": "text_delta", "delta": t_chunk}

                    raw_tcs = delta.get("tool_calls")
                    if isinstance(raw_tcs, list):
                        for item in raw_tcs:
                            if not isinstance(item, Mapping):
                                continue
                            last_progress = time.monotonic()
                            idx = int(item.get("index", 0) or 0)
                            slot = tc_acc.setdefault(
                                idx,
                                {
                                    "id": f"call_{idx}",
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                },
                            )
                            if item.get("id"):
                                slot["id"] = str(item["id"])
                            if item.get("type"):
                                slot["type"] = str(item["type"])
                            if isinstance(item.get("extra_content"), Mapping):
                                slot["extra_content"] = dict(item["extra_content"])
                            fn = item.get("function")
                            if isinstance(fn, Mapping):
                                if fn.get("name"):
                                    slot["function"]["name"] += str(fn["name"])
                                if fn.get("arguments"):
                                    slot["function"]["arguments"] += str(fn["arguments"])

                tool_calls = [tc_acc[i] for i in sorted(tc_acc.keys()) if tc_acc[i]["function"]["name"].strip()]
                yield {
                    "type": "done",
                    "content": "".join(content_parts),
                    "tool_calls": tool_calls,
                    "reasoning_content": "".join(reasoning_parts) if reasoning_parts else None,
                    "finish_reason": finish_reason,
                    "usage": usage_tuple,
                }
                return
        except (httpx.TimeoutException, httpx.TransportError):
            if attempt < eff_retries:
                delay = _compute_retry_delay(None, attempt, backoff_base_s)
                attempt += 1
                if callable(on_retry):
                    on_retry()
                await sleep_fn(delay)
                continue
            raise


async def stream_anthropic(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    api_key: str,
    model: str,
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] | None = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
    reasoning_effort: str | None = None,
    timeout_s: float = 60.0,
    stream: bool = True,
    max_retries: int = 2,
    backoff_base_s: float = 0.4,
    sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    on_attempt: Callable[[], None] | None = None,
    on_retry: Callable[[], None] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Stream from Anthropic Messages API with ephemeral prompt caching, Extended Thinking, and 429/529 backoff."""
    system_text, anth_msgs = _convert_openai_messages_to_anthropic(messages)
    eff_max_tokens = int(max_tokens) if (max_tokens is not None and int(max_tokens) > 0) else 8192
    eff_effort = str(reasoning_effort or "none").strip().lower()
    use_thinking = eff_effort in ("medium", "high") and _anthropic_supports_thinking(model)
    if use_thinking:
        budget_tokens = 8192 if eff_effort == "high" else 4096
        eff_max_tokens = max(eff_max_tokens, budget_tokens + 4096)
    else:
        budget_tokens = 0

    anth_payload: dict[str, Any] = {
        "model": model,
        "messages": anth_msgs,
        "max_tokens": eff_max_tokens,
        "stream": bool(stream),
    }
    if system_text:
        anth_payload["system"] = [
            {
                "type": "text",
                "text": system_text,
                "cache_control": {"type": "ephemeral"},
            }
        ]
    if use_thinking:
        anth_payload["thinking"] = {"type": "enabled", "budget_tokens": budget_tokens}
    elif temperature is not None:
        anth_payload["temperature"] = float(temperature)

    anth_tools = _convert_openai_tools_to_anthropic(tools, enable_cache_control=True)
    if anth_tools:
        anth_payload["tools"] = anth_tools

    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }

    eff_retries = max(0, int(max_retries))
    attempt = 0
    while True:
        if callable(on_attempt):
            on_attempt()
        try:
            async with client.stream(
                "POST",
                base_url,
                headers=headers,
                json=anth_payload,
                timeout=timeout_s,
            ) as resp:
                if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < eff_retries:
                    await resp.aread()
                    delay = _compute_retry_delay(resp, attempt, backoff_base_s)
                    attempt += 1
                    if callable(on_retry):
                        on_retry()
                    await sleep_fn(delay)
                    continue

                if resp.status_code >= 400:
                    await resp.aread()
                    resp.raise_for_status()

                ctype = str(resp.headers.get("content-type", "")).lower()
                if "text/event-stream" not in ctype or not stream:
                    raw_bytes = await resp.aread()
                    data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                    text_parts: list[str] = []
                    thinking_parts: list[str] = []
                    tcs: list[dict[str, Any]] = []
                    for blk in data.get("content") or []:
                        if not isinstance(blk, Mapping):
                            continue
                        btype = blk.get("type")
                        if btype == "thinking":
                            th = str(blk.get("thinking", ""))
                            if th:
                                thinking_parts.append(th)
                        elif btype == "text":
                            t = str(blk.get("text", ""))
                            text_parts.append(t)
                        elif btype == "tool_use":
                            tcs.append(
                                {
                                    "id": str(blk.get("id") or "toolu_0"),
                                    "type": "function",
                                    "function": {
                                        "name": str(blk.get("name") or ""),
                                        "arguments": json.dumps(blk.get("input") or {}, ensure_ascii=False),
                                    },
                                }
                            )
                    joined_thinking = "".join(thinking_parts)
                    if joined_thinking:
                        yield {"type": "reasoning_delta", "delta": joined_thinking}
                    joined = "".join(text_parts)
                    if joined:
                        yield {"type": "text_delta", "delta": joined}
                    u = data.get("usage") if isinstance(data.get("usage"), Mapping) else {}
                    yield {
                        "type": "done",
                        "content": joined,
                        "tool_calls": tcs,
                        "reasoning_content": joined_thinking or None,
                        "finish_reason": "tool_calls" if tcs else str(data.get("stop_reason") or "stop"),
                        "usage": (
                            int(u.get("input_tokens", 0) or 0),
                            int(u.get("output_tokens", 0) or 0),
                            int(u.get("cache_read_input_tokens", 0) or 0),
                        ),
                    }
                    return

                content_parts: list[str] = []
                reasoning_parts: list[str] = []
                tool_blocks: dict[int, dict[str, Any]] = {}
                finish_reason = "stop"
                p_tok = 0
                c_tok = 0
                hit_tok = 0
                stall_timeout_s = max(0.05, float(timeout_s or 60.0))
                last_progress = time.monotonic()
                line_iter = resp.aiter_lines().__aiter__()

                while True:
                    rem = stall_timeout_s - (time.monotonic() - last_progress)
                    if rem <= 0.0:
                        raise httpx.ReadTimeout("Anthropic SSE stream stalled without content progress")
                    try:
                        raw_line = await asyncio.wait_for(line_iter.__anext__(), timeout=rem)
                    except StopAsyncIteration:
                        break
                    except TimeoutError as exc:
                        raise httpx.ReadTimeout("Anthropic SSE stream stalled without content progress") from exc

                    line = raw_line.strip()
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        evt = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(evt, Mapping):
                        continue
                    etype = str(evt.get("type") or "")
                    if etype == "message_start":
                        msg_obj = evt.get("message") if isinstance(evt.get("message"), Mapping) else {}
                        u = msg_obj.get("usage") if isinstance(msg_obj.get("usage"), Mapping) else {}
                        p_tok = int(u.get("input_tokens", 0) or 0)
                        hit_tok = int(u.get("cache_read_input_tokens", 0) or 0)
                    elif etype == "content_block_start":
                        idx = int(evt.get("index", 0) or 0)
                        blk = evt.get("content_block") if isinstance(evt.get("content_block"), Mapping) else {}
                        if blk.get("type") == "tool_use":
                            last_progress = time.monotonic()
                            tool_blocks[idx] = {
                                "id": str(blk.get("id") or f"toolu_{idx}"),
                                "type": "function",
                                "function": {"name": str(blk.get("name") or ""), "arguments": ""},
                            }
                        elif blk.get("type") == "thinking" and blk.get("thinking"):
                            last_progress = time.monotonic()
                            th_init = str(blk["thinking"])
                            reasoning_parts.append(th_init)
                            yield {"type": "reasoning_delta", "delta": th_init}
                    elif etype == "content_block_delta":
                        idx = int(evt.get("index", 0) or 0)
                        delta = evt.get("delta") if isinstance(evt.get("delta"), Mapping) else {}
                        dtype = str(delta.get("type") or "")
                        if dtype == "thinking_delta":
                            th = str(delta.get("thinking") or "")
                            if th:
                                last_progress = time.monotonic()
                                reasoning_parts.append(th)
                                yield {"type": "reasoning_delta", "delta": th}
                        elif dtype == "text_delta":
                            txt = str(delta.get("text") or "")
                            if txt:
                                last_progress = time.monotonic()
                                content_parts.append(txt)
                                yield {"type": "text_delta", "delta": txt}
                        elif dtype == "input_json_delta" and idx in tool_blocks:
                            last_progress = time.monotonic()
                            tool_blocks[idx]["function"]["arguments"] += str(delta.get("partial_json") or "")
                    elif etype == "message_delta":
                        delta = evt.get("delta") if isinstance(evt.get("delta"), Mapping) else {}
                        if delta.get("stop_reason"):
                            finish_reason = str(delta["stop_reason"])
                        u = evt.get("usage") if isinstance(evt.get("usage"), Mapping) else {}
                        if "output_tokens" in u:
                            c_tok = int(u.get("output_tokens", 0) or 0)

                tcs = [tool_blocks[i] for i in sorted(tool_blocks.keys()) if tool_blocks[i]["function"]["name"]]
                for tc in tcs:
                    if not tc["function"]["arguments"].strip():
                        tc["function"]["arguments"] = "{}"
                yield {
                    "type": "done",
                    "content": "".join(content_parts),
                    "tool_calls": tcs,
                    "reasoning_content": "".join(reasoning_parts) if reasoning_parts else None,
                    "finish_reason": "tool_calls" if tcs else ("length" if finish_reason == "max_tokens" else "stop"),
                    "usage": (p_tok, c_tok, hit_tok),
                }
                return
        except (httpx.TimeoutException, httpx.TransportError):
            if attempt < eff_retries:
                delay = _compute_retry_delay(None, attempt, backoff_base_s)
                attempt += 1
                if callable(on_retry):
                    on_retry()
                await sleep_fn(delay)
                continue
            raise


async def stream_provider_completion(
    client: httpx.AsyncClient,
    *,
    provider: str,
    base_url: str,
    api_key: str,
    payload: Mapping[str, Any],
    timeout_s: float,
    stream: bool = True,
    max_retries: int = 2,
    backoff_base_s: float = 0.4,
    sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    on_attempt: Callable[[], None] | None = None,
    on_retry: Callable[[], None] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Unified resilient completion/streaming transport for OpenAI-compatible and Anthropic providers."""
    prov = str(provider or "deepseek").strip().lower()
    if prov == "anthropic":
        async for ev in stream_anthropic(
            client,
            base_url=base_url,
            api_key=api_key,
            model=str(payload.get("model") or "claude-sonnet-4-20250514"),
            messages=payload.get("messages") or (),
            tools=payload.get("tools"),
            max_tokens=payload.get("max_tokens"),
            temperature=payload.get("temperature"),
            reasoning_effort=payload.get("reasoning_effort"),
            timeout_s=timeout_s,
            stream=stream,
            max_retries=max_retries,
            backoff_base_s=backoff_base_s,
            sleep_fn=sleep_fn,
            on_attempt=on_attempt,
            on_retry=on_retry,
        ):
            yield ev
        return

    req_payload = dict(payload)
    raw_effort = str(req_payload.get("reasoning_effort") or "").strip().lower()
    model_low = str(req_payload.get("model") or "").strip().lower()
    if prov == "nvidia" and "nemotron" in model_low and "chat_template_kwargs" not in req_payload:
        raw_max = req_payload.get("max_tokens")
        has_json_fmt = bool(req_payload.get("response_format"))
        short_max = isinstance(raw_max, int) and 0 < raw_max <= 384
        if raw_effort in ("", "none", "minimal", "low") or short_max or has_json_fmt:
            req_payload["chat_template_kwargs"] = {"enable_thinking": False}
        else:
            req_payload["chat_template_kwargs"] = {"enable_thinking": True}
            if isinstance(raw_max, int) and raw_max > 0:
                req_payload["max_tokens"] = max(raw_max, 4096)
    if prov not in ("gemini", "deepseek") and not (prov == "openai" and str(req_payload.get("model") or "").startswith("o")):
        req_payload.pop("reasoning_effort", None)

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if prov == "openrouter":
        headers["HTTP-Referer"] = "http://127.0.0.1:8768"
        headers["X-Title"] = "Kiri Desktop Workbench"
    async for ev in stream_openai_compat(
        client,
        base_url=base_url,
        headers=headers,
        payload=req_payload,
        timeout_s=timeout_s,
        provider=prov,
        stream=stream,
        max_retries=max_retries,
        backoff_base_s=backoff_base_s,
        sleep_fn=sleep_fn,
        on_attempt=on_attempt,
        on_retry=on_retry,
    ):
        yield ev
