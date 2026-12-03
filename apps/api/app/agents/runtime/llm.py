"""Provider-agnostic LLM layer with schema-validated structured output (SPEC §7).

* No API key configured  -> deterministic MockLLM: every task carries a `mock` callable (the rule-based
  answer), so the whole platform runs offline and tests are reproducible.
* ANTHROPIC_API_KEY      -> Claude via the official Anthropic SDK, structured outputs (`messages.parse`).
* OPENAI_API_KEY         -> Chat Completions with a json_schema response_format (raw HTTP).
* GEMINI_API_KEY         -> generateContent with responseJsonSchema (raw HTTP).

Every live answer is validated against the task's Pydantic model. Invalid output gets one repair round
(the validation errors are fed back); if that fails too, or the provider errors, the deterministic mock
answer is used and the result is flagged `fallback_used` so the run is audited as such.
"""
from __future__ import annotations

import json
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from app.config import Settings, get_settings

log = logging.getLogger("insureos.llm")

DEFAULT_MODELS = {
    "anthropic": "claude-opus-5-5",
    "openai": "gpt-4.1",
    "gemini": "gemini-2.5-flash",
    "mock": "insureos-mock-v1",
}


class LLMProviderError(RuntimeError):
    """Transport/API failure or refusal (as opposed to an answer that fails validation)."""


@dataclass
class LLMTask[T: BaseModel]:
    name: str
    system: str
    prompt: str
    output_model: type[T]
    mock: Callable[[], T | dict[str, Any]]
    max_tokens: int = 8000


@dataclass
class LLMResult[T: BaseModel]:
    output: T
    provider: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    attempts: int = 1
    fallback_used: bool = False
    errors: list[str] = field(default_factory=list)


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Inline `$defs` references (OpenAI/Gemini accept self-contained schemas most reliably)."""
    defs = schema.get("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                target = defs[node["$ref"].split("/")[-1]]
                merged = {**walk(target), **{k: walk(v) for k, v in node.items() if k != "$ref"}}
                return merged
            return {k: walk(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(schema)


class LLMClient(ABC):
    provider: str
    model: str

    @abstractmethod
    async def complete(self, task: LLMTask, prompt: str) -> tuple[BaseModel, int, int]:
        """Return (validated output, prompt_tokens, completion_tokens). Raise ValidationError or LLMProviderError."""


class MockLLM(LLMClient):
    provider, model = "mock", DEFAULT_MODELS["mock"]

    async def complete(self, task: LLMTask, prompt: str) -> tuple[BaseModel, int, int]:
        out = task.mock()
        out = task.output_model.model_validate(out.model_dump() if isinstance(out, BaseModel) else out)
        return out, _estimate_tokens(task.system + prompt), _estimate_tokens(out.model_dump_json())


class AnthropicLLM(LLMClient):
    """Claude through the official SDK; `messages.parse` sends the JSON schema and validates the reply."""

    provider = "anthropic"

    def __init__(self, api_key: str, model: str, timeout: float, http_client: Any | None = None):
        import anthropic

        self.model = model
        self._anthropic = anthropic
        self._client = anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout, http_client=http_client)

    async def complete(self, task: LLMTask, prompt: str) -> tuple[BaseModel, int, int]:
        a = self._anthropic
        try:
            # Server-side fallback: if the model declines on policy grounds, the API re-runs the request
            # on a suitable fallback model inside the same call.
            resp = await self._client.beta.messages.parse(
                model=self.model, max_tokens=task.max_tokens, system=task.system,
                messages=[{"role": "user", "content": prompt}], output_format=task.output_model,
                output_config={"effort": "medium"},
                betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            )
        except ValidationError:
            raise
        except a.APIStatusError as exc:
            raise LLMProviderError(f"anthropic HTTP {exc.status_code}: {exc.message}") from exc
        except a.APIConnectionError as exc:
            raise LLMProviderError(f"anthropic connection error: {exc}") from exc
        if resp.stop_reason == "refusal":
            raise LLMProviderError("anthropic refused the request")
        if resp.stop_reason == "max_tokens":
            raise LLMProviderError("anthropic response truncated at max_tokens")
        if resp.parsed_output is None:
            raise LLMProviderError("anthropic returned no structured output")
        return resp.parsed_output, resp.usage.input_tokens, resp.usage.output_tokens


class OpenAILLM(LLMClient):
    provider = "openai"
    URL = "https://api.openai.com/v1/chat/completions"

    def __init__(self, api_key: str, model: str, timeout: float, transport: httpx.AsyncBaseTransport | None = None):
        self.model, self._key, self._timeout, self._transport = model, api_key, timeout, transport

    async def complete(self, task: LLMTask, prompt: str) -> tuple[BaseModel, int, int]:
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": task.system}, {"role": "user", "content": prompt}],
            "response_format": {"type": "json_schema", "json_schema": {
                "name": task.output_model.__name__, "schema": inline_refs(task.output_model.model_json_schema())}},
        }
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as c:
            try:
                r = await c.post(self.URL, json=body, headers={"Authorization": f"Bearer {self._key}"})
            except httpx.HTTPError as exc:
                raise LLMProviderError(f"openai connection error: {exc}") from exc
        if r.status_code != 200:
            raise LLMProviderError(f"openai HTTP {r.status_code}: {r.text[:300]}")
        data = r.json()
        choice = data["choices"][0]
        if choice.get("message", {}).get("refusal"):
            raise LLMProviderError("openai refused the request")
        usage = data.get("usage", {})
        out = task.output_model.model_validate_json(choice["message"]["content"] or "")
        return out, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)


class GeminiLLM(LLMClient):
    provider = "gemini"
    URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    def __init__(self, api_key: str, model: str, timeout: float, transport: httpx.AsyncBaseTransport | None = None):
        self.model, self._key, self._timeout, self._transport = model, api_key, timeout, transport

    async def complete(self, task: LLMTask, prompt: str) -> tuple[BaseModel, int, int]:
        body = {
            "systemInstruction": {"parts": [{"text": task.system}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json",
                                 "responseJsonSchema": inline_refs(task.output_model.model_json_schema())},
        }
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as c:
            try:
                r = await c.post(self.URL.format(model=self.model), json=body, headers={"x-goog-api-key": self._key})
            except httpx.HTTPError as exc:
                raise LLMProviderError(f"gemini connection error: {exc}") from exc
        if r.status_code != 200:
            raise LLMProviderError(f"gemini HTTP {r.status_code}: {r.text[:300]}")
        data = r.json()
        try:
            text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
        except (KeyError, IndexError) as exc:
            raise LLMProviderError(f"gemini returned no content ({data.get('promptFeedback')})") from exc
        usage = data.get("usageMetadata", {})
        out = task.output_model.model_validate_json(text)
        return out, usage.get("promptTokenCount", 0), usage.get("candidatesTokenCount", 0)


class StructuredLLM:
    """Runs an LLMTask: provider call -> validation -> repair round -> deterministic fallback."""

    def __init__(self, client: LLMClient, max_repairs: int = 1):
        self.client = client
        self.max_repairs = max_repairs
        self._mock = MockLLM()

    @property
    def provider(self) -> str:
        return self.client.provider

    @property
    def model(self) -> str:
        return self.client.model

    async def generate[T: BaseModel](self, task: LLMTask[T]) -> LLMResult[T]:
        start = time.perf_counter()
        errors: list[str] = []
        prompt = task.prompt
        attempts = 0
        p_tok = c_tok = 0
        if self.client.provider != "mock":
            for attempt in range(self.max_repairs + 1):
                attempts += 1
                try:
                    out, pt, ct = await self.client.complete(task, prompt)
                    return LLMResult(out, self.provider, self.model, p_tok + pt, c_tok + ct,
                                     int((time.perf_counter() - start) * 1000), attempts, False, errors)
                except ValidationError as exc:
                    msg = f"attempt {attempt + 1}: output failed schema validation: {exc.error_count()} error(s)"
                    errors.append(msg)
                    prompt = (f"{task.prompt}\n\nYour previous answer did not match the required JSON schema:\n"
                              f"{exc.errors(include_url=False, include_input=False)}\nReturn a corrected answer.")
                except LLMProviderError as exc:
                    errors.append(f"attempt {attempt + 1}: {exc}")
                    break  # transport/refusal: retrying the same prompt is the SDK's job, not ours
            log.warning("llm task %s fell back to deterministic answer: %s", task.name, "; ".join(errors))
        out, pt, ct = await self._mock.complete(task, task.prompt)
        # On fallback the run is still attributed to the configured provider, flagged fallback_used.
        return LLMResult(out, self.provider, self.model, p_tok + pt, c_tok + ct,
                         int((time.perf_counter() - start) * 1000), max(attempts, 1),
                         self.client.provider != "mock", errors)


def resolve_provider(settings: Settings) -> str:
    if settings.llm_provider:
        return settings.llm_provider.lower()
    for name, key in (("anthropic", settings.anthropic_api_key), ("openai", settings.openai_api_key),
                      ("gemini", settings.gemini_api_key)):
        if key:
            return name
    return "mock"


def build_client(settings: Settings | None = None, **transport_kw) -> LLMClient:
    st = settings or get_settings()
    provider = resolve_provider(st)
    model = st.llm_model or DEFAULT_MODELS.get(provider, "")
    if provider == "anthropic" and st.anthropic_api_key:
        return AnthropicLLM(st.anthropic_api_key, model, st.llm_timeout_sec, transport_kw.get("http_client"))
    if provider == "openai" and st.openai_api_key:
        return OpenAILLM(st.openai_api_key, model, st.llm_timeout_sec, transport_kw.get("transport"))
    if provider == "gemini" and st.gemini_api_key:
        return GeminiLLM(st.gemini_api_key, model, st.llm_timeout_sec, transport_kw.get("transport"))
    if provider not in ("mock", "anthropic", "openai", "gemini"):
        raise ValueError(f"unknown LLM_PROVIDER {provider!r}")
    return MockLLM()  # provider named but no key configured -> stay offline


_llm: StructuredLLM | None = None


def get_llm() -> StructuredLLM:
    global _llm
    if _llm is None:
        st = get_settings()
        _llm = StructuredLLM(build_client(st), st.llm_max_repair_attempts)
    return _llm


def set_llm(llm: StructuredLLM | None) -> None:
    """Override the process-wide LLM (tests, or switching provider at runtime)."""
    global _llm
    _llm = llm
