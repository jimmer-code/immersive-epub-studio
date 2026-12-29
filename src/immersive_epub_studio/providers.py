"""BYOK OpenAI-compatible translation client and built-in provider presets."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from .errors import ProviderError, ProviderFormatError


@dataclass(frozen=True, slots=True)
class ProviderPreset:
    id: str
    label: str
    base_url: str
    default_model: str
    requires_api_key: bool
    notes: str


PROVIDER_PRESETS: dict[str, ProviderPreset] = {
    "openai": ProviderPreset(
        id="openai",
        label="OpenAI",
        base_url="https://api.openai.com/v1",
        default_model="gpt-4.1-mini",
        requires_api_key=True,
        notes="Reliable JSON adherence and fast translation across major languages.",
    ),
    "deepseek": ProviderPreset(
        id="deepseek",
        label="DeepSeek",
        base_url="https://api.deepseek.com/v1",
        default_model="deepseek-chat",
        requires_api_key=True,
        notes="Lowest cost per full novel (~$0.15 for a 300-page book).",
    ),
    "openrouter": ProviderPreset(
        id="openrouter",
        label="OpenRouter",
        base_url="https://openrouter.ai/api/v1",
        default_model="google/gemini-2.5-flash",
        requires_api_key=True,
        notes="One API key to switch across Gemini, Claude, DeepSeek, and GPT models.",
    ),
    "gemini": ProviderPreset(
        id="gemini",
        label="Google Gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_model="gemini-2.5-flash",
        requires_api_key=True,
        notes="OpenAI-compatible Gemini endpoint with generous free/low-cost quota.",
    ),
    "ollama": ProviderPreset(
        id="ollama",
        label="Ollama (Local)",
        base_url="http://127.0.0.1:11434/v1",
        default_model="qwen2.5:7b",
        requires_api_key=False,
        notes="100% offline local translation on your own machine — zero API cost.",
    ),
    "custom": ProviderPreset(
        id="custom",
        label="Custom OpenAI-Compatible",
        base_url="",
        default_model="",
        requires_api_key=False,
        notes="Point to any self-hosted or third-party /v1/chat/completions endpoint.",
    ),
}

JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    provider: str
    base_url: str
    model: str
    api_key: str = ""
    timeout: float = 120.0
    temperature: float = 0.2

    @property
    def label(self) -> str:
        """Non-secret stable identity used in SQLite checkpoints (never includes api_key)."""
        normalized_url = self.base_url.rstrip("/").lower()
        digest = hashlib.sha256(f"{self.provider}|{normalized_url}|{self.model}".encode("utf-8")).hexdigest()[:8]
        return f"{self.provider}:{self.model}#{digest}"


def resolve_provider_config(
    provider: str = "openai",
    *,
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    timeout: float = 120.0,
) -> ProviderConfig:
    key = provider.strip().lower()
    preset = PROVIDER_PRESETS.get(key)
    resolved_url = (base_url or (preset.base_url if preset else "")).strip().rstrip("/")
    resolved_model = (model or (preset.default_model if preset else "")).strip()
    resolved_key = (api_key or "").strip()

    if not resolved_url:
        raise ProviderError(f"Missing base_url for provider {provider!r}.")
    if not resolved_model:
        raise ProviderError(f"Missing model name for provider {provider!r}.")
    if preset and preset.requires_api_key and not resolved_key:
        raise ProviderError(f"API key is required for preset {preset.label!r}.")
    return ProviderConfig(
        provider=key,
        base_url=resolved_url,
        model=resolved_model,
        api_key=resolved_key,
        timeout=timeout,
    )


def _extract_json_object(content: str) -> dict:
    text = content.strip()
    candidates = [text]
    fenced = JSON_FENCE_RE.search(text)
    if fenced:
        candidates.insert(0, fenced.group(1).strip())
    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(text[first_brace : last_brace + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    raise ProviderFormatError("Provider response did not contain a valid JSON object.")


class OpenAICompatClient:
    """Minimal async BYOK client for any OpenAI-compatible ``/chat/completions`` API."""

    def __init__(
        self,
        config: ProviderConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        on_usage: Callable[[int, int], None] | None = None,
    ) -> None:
        self.config = config
        self.on_usage = on_usage
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    @property
    def label(self) -> str:
        return self.config.label

    async def __aenter__(self) -> OpenAICompatClient:
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        self._client = httpx.AsyncClient(
            timeout=self.config.timeout,
            headers=headers,
            transport=self._transport,
            trust_env=urlsplit(self.config.base_url).hostname not in {"localhost", "127.0.0.1", "::1"},
        )
        return self

    async def __aexit__(self, *args: object) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _chat_json(self, system_prompt: str, user_prompt: str) -> dict:
        if self._client is None:
            raise RuntimeError("OpenAICompatClient must be used inside 'async with'.")
        url = f"{self.config.base_url.rstrip('/')}/chat/completions"
        payload = {
            "model": self.config.model,
            "temperature": self.config.temperature,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        try:
            response = await self._client.post(url, json=payload)
        except httpx.HTTPError as exc:
            raise ProviderError("Provider connection failed. Check the endpoint and network.") from exc

        if response.status_code == 400 and "response_format" in response.text.lower():
            payload.pop("response_format", None)
            try:
                response = await self._client.post(url, json=payload)
            except httpx.HTTPError as exc:
                raise ProviderError("Provider retry failed.") from exc

        if response.status_code >= 400:
            # Error bodies can echo credentials or excerpts into the checkpoint.
            raise ProviderError(f"Provider returned HTTP {response.status_code}.")

        try:
            data = response.json()
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ProviderFormatError(f"Unexpected OpenAI-compatible response shape: {exc}") from exc

        usage = data.get("usage")
        if self.on_usage and isinstance(usage, dict):
            prompt = usage.get("prompt_tokens")
            completion = usage.get("completion_tokens")
            if isinstance(prompt, int) and isinstance(completion, int):
                self.on_usage(prompt, completion)
        if not isinstance(content, str):
            raise ProviderFormatError("Provider message content was not a string.")
        if self.config.api_key and self.config.api_key in content and len(self.config.api_key) >= 8:
            raise ProviderError("The provider returned credentials in its response.")
        return _extract_json_object(content)

    async def translate_batch(
        self,
        batch: list[dict[str, object]],
        *,
        source_lang: str,
        target_lang: str,
        glossary: dict[str, str] | None = None,
        previous_context: list[dict[str, str]] | None = None,
        repair_hint: str | None = None,
    ) -> dict[str, str]:
        system_lines = [
            "You are a literary and technical book translator.",
            f"Translate every item in `units` from {source_lang} into natural, accurate {target_lang}.",
            "CRITICAL RULES:",
            "1. Preserve every inline placeholder token verbatim: ⟦n⟧, ⟦/n⟧, ⟦n/⟧, and ⟦0⟧.",
            "2. Keep paired wrap tokens properly nested around the corresponding translated phrase.",
            "3. Never invent, drop, duplicate, or alter token numbers.",
            "4. Preserve code, math, identifiers, and proper nouns faithfully.",
            '5. Return STRICT JSON only in the form: {"translations": {"<id>": "<translated text>"}}.',
        ]
        if repair_hint:
            system_lines.append(f"6. Previous attempt failed validation ({repair_hint}). Fix token integrity.")

        user_payload: dict[str, object] = {
            "target_language": target_lang,
            "units": [
                {
                    "id": item["id"],
                    "text": item["source"],
                    **({"chapter": item["chapter"]} if item.get("chapter") else {}),
                }
                for item in batch
            ],
        }
        if glossary:
            user_payload["glossary"] = glossary
        if previous_context:
            user_payload["read_only_context"] = previous_context

        parsed = await self._chat_json(
            "\n".join(system_lines),
            json.dumps(user_payload, ensure_ascii=False),
        )
        translations = parsed.get("translations")
        if not isinstance(translations, dict):
            # Tolerate flat {"<id>": "<text>"} objects from smaller local models.
            if all(isinstance(k, str) and isinstance(v, str) for k, v in parsed.items()):
                translations = parsed
            else:
                raise ProviderFormatError("JSON output missing 'translations' object.")

        return {
            str(k): v
            for k, v in translations.items()
            if isinstance(v, str)
        }

    async def extract_glossary(
        self,
        sample: dict[str, object],
        *,
        source_lang: str,
        target_lang: str,
        max_terms: int = 40,
    ) -> dict[str, str]:
        system_prompt = (
            f"Extract up to {max_terms} recurring proper nouns, character names, places, "
            f"and domain-specific technical terms from the book excerpts and propose consistent "
            f"{target_lang} translations (source language: {source_lang}).\n"
            'Return STRICT JSON only: {"glossary": {"source term": "target translation"}}.'
        )
        parsed = await self._chat_json(system_prompt, json.dumps(sample, ensure_ascii=False))
        raw = parsed.get("glossary")
        if not isinstance(raw, dict):
            return {}
        return {
            str(k).strip(): str(v).strip()
            for k, v in raw.items()
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
        }
