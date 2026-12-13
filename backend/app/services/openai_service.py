"""OpenAI access layer.

Every AI call in the application goes through `AIClient`. There are two
implementations:

* `OpenAIClient` - the real thing (structured output, web/deep research, images).
* `MockAIClient` - deterministic offline responses (`app/services/mock_ai.py`).

The rest of the code never imports `openai` directly, which is what makes the
pipeline testable without an API key and swappable later.

Performance-relevant behaviour lives here: every call is timed into the run
metrics, retries honour `Retry-After`, a 429 shrinks the calling phase's
concurrency limiter, and an unavailable model falls back once to
`settings.fallback_model` so a fast default cannot break a deployment.
"""

from __future__ import annotations

import abc
import asyncio
import base64
import json
import math
import random
import re
import time
from typing import Any, Callable, Protocol, TypeVar, runtime_checkable

from pydantic import BaseModel, ValidationError

from app.core.concurrency import note_rate_limit
from app.core.config import Settings, get_settings
from app.core.errors import AIServiceError
from app.core.logging import get_logger
from app.core.metrics import CallRecord, current_metrics
from app.services import azure_image_provider, azure_mai_image_provider

log = get_logger(__name__)

T = TypeVar("T", bound=BaseModel)


@runtime_checkable
class StreamSink(Protocol):
    """Receives real model output as it streams in, for `structured(on_delta=...)`.

    `reset()` is called immediately before every attempt (including retries),
    so a failed attempt's partial text is discarded rather than bleeding into
    the next one. When not given, `structured()` behaves exactly as before -
    one blocking call, no streaming.
    """

    def reset(self) -> None: ...
    def append(self, delta: str) -> None: ...

_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)
_MISSING_MODEL_MARKERS = ("model_not_found", "does not exist", "do not have access")


class ResearchResult(BaseModel):
    text: str = ""
    citations: list[dict[str, str]] = []
    model: str = ""
    mode: str = "fast"
    # Set when the search call was able to return the structured payload itself,
    # which saves the second shaping call.
    structured: dict[str, Any] | None = None


class AIClient(abc.ABC):
    """Interface used by every agent."""

    is_mock: bool = False

    @abc.abstractmethod
    async def structured(
        self,
        *,
        schema: type[T],
        system: str,
        user: str,
        model: str | None = None,
        purpose: str = "",
        phase: str = "default",
        max_output_tokens: int | None = None,
        on_delta: StreamSink | None = None,
        image: bytes | None = None,
    ) -> T:
        """Return an instance of `schema` produced by the model.

        When `on_delta` is given, the *initial* attempt streams real model
        output to it as it arrives (a retry or the validation-repair pass
        still happen as plain blocking calls - see the real implementation).

        When `image` is given (PNG/JPEG bytes), it's attached to the user
        message as vision input alongside `user`'s own text - for reading
        back what a generated image actually contains (see
        ImageService._check_generated_text), never for anything the model
        itself needs to draw.
        """

    @abc.abstractmethod
    async def research(
        self,
        *,
        prompt: str,
        deep: bool = False,
        system: str = "",
        schema: type[BaseModel] | None = None,
        phase: str = "research",
        purpose: str = "",
        on_event: Callable[[str], None] | None = None,
    ) -> ResearchResult:
        """Gather grounded notes, using web search where the model supports it.

        When `schema` is given the client tries to have the same call return the
        structured payload, saving a second round trip.

        When `on_event` is given, the underlying web-search tool's own
        progress (what it's searching for, which page it's opening) is
        reported to it as short human-readable lines as they happen. When
        not given, behaviour is unchanged - one blocking call.

        `purpose` tags this call in cost/telemetry recording (see `_record`),
        exactly like `structured()`'s own `purpose` - optional, defaults to
        a generic `research[fast|deep]` label, so the one pre-existing
        caller (app.agents.research.ResearchAgent, never passes it) is
        unaffected. Added so a second caller of this method (app.services.
        plagiarism_qa's web-search check) can be told apart from the
        chapter-research phase in telemetry and in tests that count calls
        by kind (see test_performance.py's own `research_calls` filter).
        """

    @abc.abstractmethod
    async def image(
        self, *, prompt: str, size: str | None = None, phase: str = "image", provider: str | None = None
    ) -> bytes:
        """Return PNG bytes. `provider` overrides `settings.image_provider`
        for this one call only (e.g. ImageService forcing a textbook-style
        illustration through a specific provider) - never mutates settings,
        so every other call keeps using the configured default."""

    @abc.abstractmethod
    async def image_edit(
        self,
        *,
        prompt: str,
        image: bytes,
        size: str | None = None,
        phase: str = "image",
        provider: str | None = None,
    ) -> bytes:
        """A genuine image-to-image EDIT: `image` (the existing picture's
        real bytes, read from disk by the caller - never a URL, never a
        text description of it) is sent to the provider's own editing
        endpoint alongside `prompt` (the correction instruction), and the
        provider's response is the EDITED result, not a fresh unrelated
        generation. Raises AIServiceError on any failure - including when
        the resolved provider/deployment doesn't actually support editing
        - and the caller must NEVER catch that and silently fall back to
        `image()` (text-to-image) instead; see ImageService._edit_
        illustration's own docstring for why ("never claim an image was
        edited when it was actually regenerated"). Returns PNG bytes, the
        same contract as `image()`."""

    @abc.abstractmethod
    async def embed(
        self, *, texts: list[str], model: str | None = None, phase: str = "embedding"
    ) -> list[list[float]]:
        """Return one embedding vector per input text, same order as `texts`.

        Callers (EmbeddingService) are responsible for batching and for
        treating any failure here as soft - this method itself may raise.
        """


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def strip_fences(text: str) -> str:
    return _FENCE_RE.sub("", text or "").strip()


def extract_json_object(text: str) -> dict[str, Any]:
    """Tolerant JSON extraction - models occasionally wrap or prefix output."""
    cleaned = strip_fences(text)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            pass
    raise AIServiceError(
        "Model did not return valid JSON", details={"preview": cleaned[:400]}
    )


def schema_hint(schema: type[BaseModel]) -> str:
    return json.dumps(schema.model_json_schema(), ensure_ascii=False)


def _describe_web_search_action(item: Any) -> str | None:
    """One short human-readable line for a `web_search_call` output item's
    own `action` (search/open_page/find - see the Responses API streaming
    event `response.output_item.added`), or None for a shape we don't
    recognise. Every field access is defensive: a line worth showing is a
    bonus, never something worth failing the research call over."""
    action = getattr(item, "action", None)
    action_type = getattr(action, "type", None)
    if action_type == "search":
        query = getattr(action, "query", None)
        if not query:
            queries = getattr(action, "queries", None) or []
            query = queries[0] if queries else None
        return f"\U0001f50d Searching: {query}" if query else None
    if action_type == "open_page":
        url = getattr(action, "url", None)
        return f"\U0001f4c4 Reading: {url}" if url else None
    if action_type == "find":
        pattern = getattr(action, "pattern", None)
        url = getattr(action, "url", None)
        if pattern and url:
            return f'\U0001f50e Looking for "{pattern}" on {url}'
        return None
    return None


def _status_of(exc: Exception) -> int | None:
    status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    return status if isinstance(status, int) else None


def _retry_after(exc: Exception) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    for key in ("retry-after", "Retry-After"):
        value = headers.get(key) if hasattr(headers, "get") else None
        if value:
            try:
                return float(value)
            except (TypeError, ValueError):
                return None
    return None


# ---------------------------------------------------------------------------
# real client
# ---------------------------------------------------------------------------


class OpenAIClient(AIClient):
    is_mock = False

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._client = None
        self._azure_clients: dict[str, Any] = {}  # keyed by endpoint URL
        self._unavailable_models: set[str] = set()

    # --- plumbing ---------------------------------------------------------
    @property
    def client(self):
        """The plain OpenAI client - used for ONE thing only as of the Azure
        text-model migration: `embed()`. Every text-generation path
        (`structured`/`research`) goes through `_client_for` instead, which
        never reads `openai_api_key` - see that setting's own docstring for
        why embeddings alone stayed on direct OpenAI."""
        if self._client is None:
            try:
                from openai import AsyncOpenAI
            except ImportError as exc:  # pragma: no cover
                raise AIServiceError("The `openai` package is not installed") from exc
            if not self.settings.openai_api_key:
                raise AIServiceError("OPENAI_API_KEY is not configured")
            kwargs: dict[str, Any] = {
                "api_key": self.settings.openai_api_key,
                "timeout": self.settings.request_timeout,
                "max_retries": 0,  # we handle retries ourselves
            }
            if self.settings.openai_base_url:
                kwargs["base_url"] = self.settings.openai_base_url
            self._client = AsyncOpenAI(**kwargs)
        return self._client

    # Logical model name -> which Settings fields carry its Azure resource.
    # Every text-generation request in this application names one of these
    # three logical models (writer_model/editor_model/.../deep_research_model
    # all default to one of them) - a name outside this table is a real
    # misconfiguration, not a value this method should silently guess at.
    _AZURE_TEXT_MODELS: dict[str, tuple[str, str, str]] = {
        "gpt-5": ("azure_gpt5_endpoint", "azure_gpt5_api_key", "azure_gpt5_deployment"),
        "gpt-5-mini": ("azure_gpt5_mini_endpoint", "azure_gpt5_mini_api_key", "azure_gpt5_mini_deployment"),
        "gpt-5.5": ("azure_gpt55_endpoint", "azure_gpt55_api_key", "azure_gpt55_deployment"),
    }

    def _client_for(self, model_name: str) -> tuple[Any, str]:
        """Resolve a logical model name (e.g. "gpt-5-mini", from
        settings.writer_model/.../deep_research_model) to the (client,
        deployment_name) pair the actual API call must use.

        Each of the 3 models is its own Azure resource with its own
        endpoint/key/deployment - confirmed from Microsoft's own docs
        (the "Web search with the Responses API" how-to): Azure's
        `/openai/v1/` compatibility endpoint works with the PLAIN
        `AsyncOpenAI` SDK client unmodified, just `base_url`+`api_key`
        pointed at that resource - no `AsyncAzureOpenAI`, no `api-version`.
        One client per resource is cached (keyed by endpoint) rather than
        rebuilt per call. The `model` field on the actual request must be
        the DEPLOYMENT name, never the logical name, unless they happen to
        be spelled the same - callers use the returned `deployment_name`
        for that field, never `model_name` itself.

        Raises AIServiceError with a specific, actionable message (naming
        the exact missing env vars) for an unrecognised model name or an
        incompletely-configured resource - never silently falls through to
        the plain OpenAI client (see `client` above, which this method
        never touches)."""
        fields = self._AZURE_TEXT_MODELS.get(model_name)
        if fields is None:
            raise AIServiceError(
                f"Unknown model {model_name!r} - no Azure deployment is configured for it. "
                f"Expected one of: {', '.join(self._AZURE_TEXT_MODELS)}"
            )
        endpoint_field, api_key_field, deployment_field = fields
        endpoint = getattr(self.settings, endpoint_field)
        api_key = getattr(self.settings, api_key_field)
        deployment = getattr(self.settings, deployment_field)
        if not (endpoint.strip() and api_key.strip() and deployment.strip()):
            raise AIServiceError(
                f"Azure configuration for model {model_name!r} is incomplete - set "
                f"{endpoint_field.upper()}, {api_key_field.upper()} and {deployment_field.upper()}"
            )
        if endpoint not in self._azure_clients:
            try:
                from openai import AsyncOpenAI
            except ImportError as exc:  # pragma: no cover
                raise AIServiceError("The `openai` package is not installed") from exc
            self._azure_clients[endpoint] = AsyncOpenAI(
                base_url=endpoint,
                api_key=api_key,
                timeout=self.settings.request_timeout,
                max_retries=0,  # we handle retries ourselves
            )
        return self._azure_clients[endpoint], deployment

    def _resolve_model(self, model: str) -> str:
        """Swap a model we already know is unavailable for the fallback."""
        if model in self._unavailable_models and self.settings.fallback_model:
            return self.settings.fallback_model
        return model

    @staticmethod
    def _is_missing_model(exc: Exception) -> bool:
        if _status_of(exc) not in (400, 403, 404):
            return False
        message = str(exc).lower()
        return any(marker in message for marker in _MISSING_MODEL_MARKERS)

    async def _with_retries(self, label: str, phase: str, factory):
        """Returns (result, retries). Raises AIServiceError when out of attempts."""
        attempts = self.settings.max_call_retries
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return await factory(), attempt - 1
            except Exception as exc:  # noqa: BLE001 - normalised below
                last_error = exc
                status = _status_of(exc)
                if status == 429:
                    await note_rate_limit(phase)
                if not self._is_retryable(exc) or attempt == attempts:
                    break
                delay = _retry_after(exc) or min(2**attempt + random.random(), 30)
                log.warning(
                    "%s failed (attempt %s/%s): %s - retrying in %.1fs",
                    label,
                    attempt,
                    attempts,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
        raise AIServiceError(f"{label} failed: {last_error}") from last_error

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        status = _status_of(exc)
        if status is not None and (status == 429 or status >= 500):
            return True
        name = type(exc).__name__
        return name in {
            "APIConnectionError",
            "APITimeoutError",
            "RateLimitError",
            "InternalServerError",
            "APIConnectionTimeoutError",
        }

    def _record(
        self,
        *,
        kind: str,
        purpose: str,
        model: str,
        started: float,
        retries: int,
        usage: Any = None,
        failed: bool = False,
        provider: str = "",
        used_fallback: bool = False,
        megapixels: float = 0.0,
    ) -> None:
        metrics = current_metrics()
        if metrics is None:
            return
        input_tokens = output_tokens = cached_input_tokens = 0
        if usage is not None:
            input_tokens = (
                getattr(usage, "prompt_tokens", None) or getattr(usage, "input_tokens", 0) or 0
            )
            output_tokens = (
                getattr(usage, "completion_tokens", None)
                or getattr(usage, "output_tokens", 0)
                or 0
            )
            # Pure observability (see CallRecord.cached_input_tokens) - which
            # of `input_tokens` the provider served from its own prompt
            # cache. Chat Completions names this `prompt_tokens_details.
            # cached_tokens`; the Responses API (used by .research()) names
            # the equivalent `input_tokens_details.cached_tokens` - checked
            # in that order since `prompt_tokens_details` can be present-but-
            # None on a Responses-API usage object. Never guessed: 0 when
            # neither field exists on this particular usage object.
            details = getattr(usage, "prompt_tokens_details", None) or getattr(
                usage, "input_tokens_details", None
            )
            cached_input_tokens = getattr(details, "cached_tokens", 0) or 0
        metrics.record_call(
            CallRecord(
                kind=kind,
                purpose=purpose or kind,
                model=model,
                seconds=time.perf_counter() - started,
                input_tokens=int(input_tokens),
                output_tokens=int(output_tokens),
                megapixels=megapixels,
                retries=retries,
                failed=failed,
                provider=provider,
                used_fallback=used_fallback,
                cached_input_tokens=int(cached_input_tokens),
            )
        )

    @staticmethod
    def _megapixels_for(size: str | None) -> float:
        """Real output resolution in megapixels, rounded UP to the next whole
        megapixel - matches Azure's own documented FLUX.2-flex billing rule
        (1 megapixel == 1024x1024; any resolution rounds up to the next
        whole megapixel) exactly, so this is the real billed quantity, not
        an approximation of it. Returns 0.0 for an unparseable/missing size
        rather than guessing - a cost estimate must never silently invent a
        resolution it was never actually given."""
        if not size:
            return 0.0
        try:
            width_text, height_text = size.lower().split("x", 1)
            width, height = int(width_text), int(height_text)
        except (ValueError, AttributeError):
            return 0.0
        if width <= 0 or height <= 0:
            return 0.0
        return float(math.ceil((width * height) / 1_048_576))

    # --- structured output -------------------------------------------------
    async def structured(
        self,
        *,
        schema: type[T],
        system: str,
        user: str,
        model: str | None = None,
        purpose: str = "",
        phase: str = "default",
        max_output_tokens: int | None = None,
        on_delta: StreamSink | None = None,
        image: bytes | None = None,
    ) -> T:
        requested = model or self.settings.writer_model
        model_name = self._resolve_model(requested)
        label = f"structured[{purpose or schema.__name__}]"
        json_schema = schema.model_json_schema()
        started = time.perf_counter()
        metrics = current_metrics()
        if metrics:
            metrics.call_started()
        usage: Any = None
        retries = 0
        # Built once - every retry/repair attempt below reuses the exact
        # same vision input, so a garbled first read never becomes a
        # different (better or worse) read on retry for reasons unrelated
        # to the prompt itself.
        user_content: Any = user
        if image is not None:
            b64 = base64.b64encode(image).decode("ascii")
            user_content = [
                {"type": "text", "text": user},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ]

        async def call(
            response_format: dict[str, Any],
            system_prompt: str,
            name: str,
            stream_sink: StreamSink | None = None,
        ) -> str:
            nonlocal usage
            client, deployment = self._client_for(name)
            kwargs: dict[str, Any] = {
                "model": deployment,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                "response_format": response_format,
            }
            if max_output_tokens:
                kwargs["max_completion_tokens"] = max_output_tokens

            if stream_sink is None:
                completion = await client.chat.completions.create(**kwargs)
                usage = getattr(completion, "usage", None)
                return completion.choices[0].message.content or ""

            # Real token streaming: reset right before this attempt starts so a
            # retry never mixes a failed attempt's text into the next one.
            stream_sink.reset()
            kwargs["stream"] = True
            kwargs["stream_options"] = {"include_usage": True}
            parts: list[str] = []
            stream = await client.chat.completions.create(**kwargs)
            async for event in stream:
                if getattr(event, "usage", None) is not None:
                    usage = event.usage
                if not event.choices:
                    continue
                delta = event.choices[0].delta.content
                if delta:
                    parts.append(delta)
                    stream_sink.append(delta)
            return "".join(parts)

        schema_format = {
            "type": "json_schema",
            "json_schema": {
                "name": schema.__name__.lower(),
                "schema": json_schema,
                "strict": False,
            },
        }
        json_format = {"type": "json_object"}
        system_with_schema = (
            f"{system}\n\nReturn a single JSON object that conforms to this JSON Schema:\n"
            f"{json.dumps(json_schema, ensure_ascii=False)}"
        )

        failed = True
        try:
            try:
                raw, retries = await self._with_retries(
                    label, phase, lambda: call(schema_format, system, model_name, on_delta)
                )
            except AIServiceError as exc:
                if self._is_missing_model_error(exc) and model_name != self.settings.fallback_model:
                    log.warning(
                        "%s: model '%s' unavailable - falling back to '%s'",
                        label,
                        model_name,
                        self.settings.fallback_model,
                    )
                    self._unavailable_models.add(requested)
                    model_name = self.settings.fallback_model
                    raw, retries = await self._with_retries(
                        label, phase, lambda: call(schema_format, system, model_name, on_delta)
                    )
                else:
                    log.warning(
                        "%s: json_schema mode unavailable (%s) - falling back", label, exc
                    )
                    raw, retries = await self._with_retries(
                        label,
                        phase,
                        lambda: call(json_format, system_with_schema, model_name, on_delta),
                    )

            try:
                result = schema.model_validate(extract_json_object(raw))
            except (ValidationError, AIServiceError) as exc:
                log.warning("%s: invalid payload, one repair pass: %s", label, exc)
                repair_system = (
                    f"{system_with_schema}\n\nYour previous answer was rejected with these "
                    f"validation errors:\n{exc}\nReturn corrected JSON only."
                )
                repaired, extra = await self._with_retries(
                    label + ":repair", phase, lambda: call(json_format, repair_system, model_name)
                )
                retries += extra + 1
                try:
                    result = schema.model_validate(extract_json_object(repaired))
                except (ValidationError, AIServiceError) as final_exc:
                    raise AIServiceError(
                        f"{label}: model output failed validation twice: {final_exc}"
                    ) from final_exc
            failed = False
            return result
        finally:
            self._record(
                kind="structured",
                purpose=purpose or schema.__name__,
                model=model_name,
                started=started,
                retries=retries,
                usage=usage,
                failed=failed,
                provider="azure",
                used_fallback=model_name != requested,
            )
            if metrics:
                metrics.call_finished()

    @staticmethod
    def _is_missing_model_error(exc: AIServiceError) -> bool:
        message = str(exc).lower()
        return any(marker in message for marker in _MISSING_MODEL_MARKERS)

    # --- research ----------------------------------------------------------
    async def research(
        self,
        *,
        prompt: str,
        deep: bool = False,
        system: str = "",
        schema: type[BaseModel] | None = None,
        phase: str = "research",
        purpose: str = "",
        on_event: Callable[[str], None] | None = None,
    ) -> ResearchResult:
        requested = self.settings.deep_research_model if deep else self.settings.research_model
        model_name = self._resolve_model(requested)
        # Both fast and deep use the current, recommended `web_search` tool -
        # per Microsoft's own docs, the OLDER `web_search_preview` "is
        # supported but not recommended. It has limitations." Deep research
        # used `web_search_preview` before this migration because the old
        # `o4-mini-deep-research` model was OpenAI's own specialised
        # deep-research model with its own tool-variant expectations; now
        # that deep research is `gpt-5.5` + `reasoning.effort` like any other
        # Responses API call (see deep_research_reasoning_effort below), there
        # is no reason left for fast/deep to use different tool types.
        tool = {"type": "web_search"}
        instructions = system or "You are a meticulous research assistant."
        label = f"research[{'deep' if deep else 'fast'}]"
        started = time.perf_counter()
        metrics = current_metrics()
        if metrics:
            metrics.call_started()

        want_structured = schema is not None and self.settings.single_call_research

        async def call(tools: list[dict[str, Any]] | None, structured_output: bool):
            client, deployment = self._client_for(model_name)
            kwargs: dict[str, Any] = {
                "model": deployment,
                "input": prompt,
                "instructions": instructions,
            }
            if tools:
                kwargs["tools"] = tools
            if structured_output and schema is not None:
                kwargs["text"] = {
                    "format": {
                        "type": "json_schema",
                        "name": schema.__name__.lower(),
                        "schema": schema.model_json_schema(),
                        "strict": False,
                    }
                }
            if deep and self.settings.deep_research_reasoning_effort:
                # Genuine multi-step/agentic search, not just a bigger model
                # doing one shallow search - see deep_research_reasoning_
                # effort's own docstring (Settings) for why this is required,
                # not optional, to preserve the old deep-research behaviour.
                kwargs["reasoning"] = {"effort": self.settings.deep_research_reasoning_effort}
            if on_event is None:
                return await client.responses.create(**kwargs)

            # Streaming path: same call, `stream=True`, translating the
            # web-search tool's own progress events into short lines while
            # we wait for the one event (`response.completed`) that carries
            # the exact same `Response` object the non-streaming call above
            # returns - every line below this function is unaffected by
            # which path produced that object.
            kwargs["stream"] = True
            stream = await client.responses.create(**kwargs)
            final_response = None
            async for event in stream:
                event_type = getattr(event, "type", None)
                # A `web_search_call` item's `action` is still None on
                # `.added` (verified against a live streaming call) - it's
                # only populated once the call actually finishes, on
                # `.done`, which is also when it's safe to say what was
                # searched/read (not "about to").
                if event_type == "response.output_item.done":
                    item = getattr(event, "item", None)
                    if getattr(item, "type", None) == "web_search_call":
                        line = _describe_web_search_action(item)
                        if line:
                            on_event(line)
                elif event_type == "response.completed":
                    final_response = getattr(event, "response", None)
            return final_response

        retries = 0
        response = None
        payload: dict[str, Any] | None = None
        failed = True

        try:
            if want_structured:
                # One call that searches AND returns the structured artifact.
                try:
                    response, retries = await self._with_retries(
                        label + ":structured", phase, lambda: call([tool], True)
                    )
                    payload = extract_json_object(self._response_text(response))
                except Exception as exc:  # noqa: BLE001 - any failure falls back
                    log.info(
                        "%s: combined search+structured unavailable (%s) - using two calls",
                        label,
                        exc,
                    )
                    response = None
                    payload = None

            if response is None:
                try:
                    response, retries = await self._with_retries(
                        label, phase, lambda: call([tool], False)
                    )
                except AIServiceError as exc:
                    if (
                        self._is_missing_model_error(exc)
                        and model_name != self.settings.fallback_model
                    ):
                        self._unavailable_models.add(requested)
                        model_name = self.settings.fallback_model
                        response, retries = await self._with_retries(
                            label, phase, lambda: call([tool], False)
                        )
                    else:
                        log.warning(
                            "%s: web search unavailable (%s) - retrying ungrounded", label, exc
                        )
                        response, retries = await self._with_retries(
                            label + ":no-tools", phase, lambda: call(None, False)
                        )

            failed = False
            return ResearchResult(
                text=self._response_text(response),
                citations=self._citations(response),
                model=model_name,
                mode="deep" if deep else "fast",
                structured=payload,
            )
        finally:
            self._record(
                kind="research",
                purpose=purpose or label,
                model=model_name,
                started=started,
                retries=retries,
                usage=getattr(response, "usage", None),
                failed=failed,
                provider="azure",
                used_fallback=model_name != requested,
            )
            if metrics:
                metrics.call_finished()

    @staticmethod
    def _response_text(response: Any) -> str:
        text = getattr(response, "output_text", None)
        if text:
            return text
        chunks: list[str] = []
        for item in getattr(response, "output", []) or []:
            for part in getattr(item, "content", []) or []:
                value = getattr(part, "text", None)
                if isinstance(value, str):
                    chunks.append(value)
        return "\n".join(chunks)

    @staticmethod
    def _citations(response: Any) -> list[dict[str, str]]:
        found: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in getattr(response, "output", []) or []:
            for part in getattr(item, "content", []) or []:
                for annotation in getattr(part, "annotations", []) or []:
                    url = getattr(annotation, "url", None)
                    if url and url not in seen:
                        seen.add(url)
                        found.append(
                            {"title": getattr(annotation, "title", "") or url, "url": url}
                        )
        return found

    # --- images ------------------------------------------------------------
    async def image(
        self, *, prompt: str, size: str | None = None, phase: str = "image", provider: str | None = None
    ) -> bytes:
        """Dispatches on `provider` if given, else `settings.image_provider`
        (default "azure", FLUX.2-flex - see that field's own docstring for
        why gpt-image-1 is no longer the default anywhere); "azure_mai"
        routes through app.services.azure_mai_image_provider (MAI-Image-2.6)
        instead; "openai" still works if explicitly configured. Never
        silently falls back from one to another on an unrecognised value -
        that could mask a real production misconfiguration, so it fails
        clearly instead (see the user's own "Do not silently fall back"
        requirement). The blank-config guard below also now defaults to
        "azure", not "openai" - a genuinely unconfigured deployment fails
        clearly on a missing Azure endpoint/key rather than silently
        reaching gpt-image-1. Every path still returns the same (prompt,
        size) -> PNG bytes contract every caller (ImageService) already
        relies on."""
        resolved = (provider or self.settings.image_provider or "azure").strip().lower()
        if resolved == "azure":
            return await self._image_azure(prompt=prompt, size=size, phase=phase)
        if resolved == "azure_mai":
            return await self._image_azure_mai(prompt=prompt, size=size, phase=phase)
        if resolved == "azure_openai":
            return await self._image_azure_openai(prompt=prompt, size=size, phase=phase)
        if resolved != "openai":
            raise AIServiceError(
                f"Unsupported image_provider {resolved!r} - expected 'openai', 'azure', 'azure_mai' or 'azure_openai'"
            )
        return await self._image_openai(prompt=prompt, size=size, phase=phase)

    async def _image_openai(
        self, *, prompt: str, size: str | None, phase: str
    ) -> bytes:
        """The original (and still default) OpenAI gpt-image-1 path -
        unchanged from before `image()` grew a provider dispatch above it."""
        started = time.perf_counter()
        metrics = current_metrics()
        if metrics:
            metrics.call_started()

        async def call():
            return await self.client.images.generate(
                model=self.settings.image_model,
                prompt=prompt,
                size=size or self.settings.image_size,
                n=1,
            )

        retries = 0
        failed = True
        try:
            response, retries = await self._with_retries("image", phase, call)
            item = response.data[0]
            b64 = getattr(item, "b64_json", None)
            if b64:
                failed = False
                return base64.b64decode(b64)
            url = getattr(item, "url", None)
            if url:
                import httpx

                async with httpx.AsyncClient(timeout=120) as http:
                    fetched = await http.get(url)
                    fetched.raise_for_status()
                    failed = False
                    return fetched.content
            raise AIServiceError("Image response contained neither b64_json nor url")
        finally:
            self._record(
                kind="image",
                purpose="image",
                model=self.settings.image_model,
                started=started,
                retries=retries,
                failed=failed,
                provider="openai",
                megapixels=self._megapixels_for(size or self.settings.image_size),
            )
            if metrics:
                metrics.call_finished()

    async def _image_azure(
        self, *, prompt: str, size: str | None, phase: str
    ) -> bytes:
        """Microsoft Azure AI Foundry FLUX.2-flex - see
        app.services.azure_image_provider.generate_image for the actual
        HTTP call, retry policy and error handling (deliberately NOT a
        reuse of `_with_retries`/`_is_retryable`, which assume OpenAI SDK
        exception shapes - see that module's own docstring). This wrapper
        only adds the same call-metrics recording the OpenAI path gets, so
        image generation stays observable the same way regardless of which
        provider answered."""
        started = time.perf_counter()
        metrics = current_metrics()
        if metrics:
            metrics.call_started()
        failed = False
        try:
            return await azure_image_provider.generate_image(
                prompt=prompt, size=size or self.settings.image_size, settings=self.settings
            )
        except Exception:
            failed = True
            raise
        finally:
            self._record(
                kind="image",
                purpose="image",
                model="FLUX.2-flex",
                started=started,
                retries=0,
                failed=failed,
                provider="azure",
                megapixels=self._megapixels_for(size or self.settings.image_size),
            )
            if metrics:
                metrics.call_finished()

    async def _image_azure_mai(
        self, *, prompt: str, size: str | None, phase: str
    ) -> bytes:
        """Microsoft Foundry MAI-Image-2.6 - see app.services.
        azure_mai_image_provider.generate_image for the actual HTTP call,
        retry policy and error handling (deliberately NOT a reuse of
        `_with_retries`/`_is_retryable`, which assume OpenAI SDK exception
        shapes - same reasoning as `_image_azure` above, and deliberately
        NOT a reuse of azure_image_provider itself, since MAI-Image-2.6's
        auth header and request body differ from FLUX.2-flex - see that
        module's own docstring). This wrapper only adds the same
        call-metrics recording every other image path gets, so generation
        stays observable the same way regardless of which provider
        answered. Any failure here propagates to the caller unchanged -
        never silently retried against a different provider, since the
        whole point of this route is to stop spending OpenAI credits on
        textbook-style images."""
        started = time.perf_counter()
        metrics = current_metrics()
        if metrics:
            metrics.call_started()
        failed = False
        try:
            return await azure_mai_image_provider.generate_image(
                prompt=prompt, size=size or self.settings.image_size, settings=self.settings
            )
        except Exception:
            failed = True
            raise
        finally:
            self._record(
                kind="image",
                purpose="image",
                model="MAI-Image-2.6",
                started=started,
                retries=0,
                failed=failed,
                provider="azure_mai",
                megapixels=self._megapixels_for(size or self.settings.image_size),
            )
            if metrics:
                metrics.call_finished()

    def _image_azure_openai_client(self) -> tuple[Any, str]:
        """(client, deployment_name) for the Azure-hosted GPT-Image-2.5-
        Sunburst deployment (`textbook_image_provider == "azure_openai"`).

        Same shape as `_client_for` (required-together validation, one
        cached `AsyncOpenAI` client per endpoint in `self._azure_clients`)
        but for a single dedicated image resource rather than a lookup
        table of several text models - same reasoning as
        `_embedding_client` above. Per Microsoft's own docs (see
        Settings.azure_gpt25_sunburst_endpoint's own docstring), this
        resource's `/openai/v1` endpoint works with the PLAIN `AsyncOpenAI`
        SDK client unmodified - no `AsyncAzureOpenAI`, no `api-version`."""
        endpoint = self.settings.azure_gpt25_sunburst_endpoint
        api_key = self.settings.azure_gpt25_sunburst_api_key
        deployment = self.settings.azure_gpt25_sunburst_deployment
        if not (endpoint.strip() and api_key.strip() and deployment.strip()):
            raise AIServiceError(
                "Azure GPT-Image-2.5-Sunburst configuration is incomplete - set "
                "AZURE_GPT25_SUNBURST_ENDPOINT, AZURE_GPT25_SUNBURST_API_KEY and "
                "AZURE_GPT25_SUNBURST_DEPLOYMENT"
            )
        if endpoint not in self._azure_clients:
            try:
                from openai import AsyncOpenAI
            except ImportError as exc:  # pragma: no cover
                raise AIServiceError("The `openai` package is not installed") from exc
            self._azure_clients[endpoint] = AsyncOpenAI(
                base_url=endpoint,
                api_key=api_key,
                timeout=self.settings.request_timeout,
                max_retries=0,  # we handle retries ourselves
            )
        return self._azure_clients[endpoint], deployment

    async def _image_azure_openai(
        self, *, prompt: str, size: str | None, phase: str
    ) -> bytes:
        """Azure-hosted GPT-Image-2.5-Sunburst, reached through the plain
        OpenAI SDK (see `_image_azure_openai_client`) - same request/
        response shape as `_image_openai` (direct OpenAI), just a
        different client/deployment, so `_with_retries` (which assumes
        OpenAI SDK exception shapes) applies unchanged here too, unlike
        `_image_azure`/`_image_azure_mai`'s raw-httpx providers."""
        started = time.perf_counter()
        metrics = current_metrics()
        if metrics:
            metrics.call_started()

        async def call():
            client, deployment = self._image_azure_openai_client()
            return await client.images.generate(
                model=deployment,
                prompt=prompt,
                size=size or self.settings.image_size,
                n=1,
            )

        retries = 0
        failed = True
        try:
            response, retries = await self._with_retries("image", phase, call)
            item = response.data[0]
            b64 = getattr(item, "b64_json", None)
            if b64:
                failed = False
                return base64.b64decode(b64)
            url = getattr(item, "url", None)
            if url:
                import httpx

                async with httpx.AsyncClient(timeout=120) as http:
                    fetched = await http.get(url)
                    fetched.raise_for_status()
                    failed = False
                    return fetched.content
            raise AIServiceError("Image response contained neither b64_json nor url")
        finally:
            self._record(
                kind="image",
                purpose="image",
                model="gpt-image-2.5-sunburst",
                started=started,
                retries=retries,
                failed=failed,
                provider="azure_openai",
                megapixels=self._megapixels_for(size or self.settings.image_size),
            )
            if metrics:
                metrics.call_finished()

    async def image_edit(
        self,
        *,
        prompt: str,
        image: bytes,
        size: str | None = None,
        phase: str = "image",
        provider: str | None = None,
    ) -> bytes:
        """Dispatches exactly like `image()` (same `provider` override /
        `settings.image_provider` default, same unsupported-value error) -
        see that method's own docstring - but to each provider's real
        image-to-image EDIT endpoint instead of text-to-image generation.
        Never silently falls back to `image()` on an unrecognised or
        unconfigured provider; the caller (ImageService._edit_illustration)
        is responsible for the "never claim edited when actually
        regenerated" contract on any failure raised here."""
        resolved = (provider or self.settings.image_provider or "azure").strip().lower()
        if resolved == "azure":
            return await self._image_edit_azure(prompt=prompt, image=image, size=size, phase=phase)
        if resolved == "azure_mai":
            return await self._image_edit_azure_mai(prompt=prompt, image=image, size=size, phase=phase)
        if resolved == "azure_openai":
            return await self._image_edit_azure_openai(prompt=prompt, image=image, size=size, phase=phase)
        if resolved != "openai":
            raise AIServiceError(
                f"Unsupported image_provider {resolved!r} - expected 'openai', 'azure', 'azure_mai' or 'azure_openai'"
            )
        return await self._image_edit_openai(prompt=prompt, image=image, size=size, phase=phase)

    async def _image_edit_openai(
        self, *, prompt: str, image: bytes, size: str | None, phase: str
    ) -> bytes:
        """gpt-image-1's own native `images.edit` call - the OpenAI SDK
        accepts the image as a real file-like object (a BytesIO wrapping
        the actual bytes, named so the SDK's own multipart encoder can
        infer a content type), never a URL or a text description."""
        import io

        started = time.perf_counter()
        metrics = current_metrics()
        if metrics:
            metrics.call_started()

        async def call():
            source = io.BytesIO(image)
            source.name = "original.png"
            return await self.client.images.edit(
                model=self.settings.image_model,
                image=source,
                prompt=prompt,
                n=1,
                size=size or self.settings.image_size,
            )

        retries = 0
        failed = True
        try:
            response, retries = await self._with_retries("image_edit", phase, call)
            item = response.data[0]
            b64 = getattr(item, "b64_json", None)
            if b64:
                failed = False
                return base64.b64decode(b64)
            url = getattr(item, "url", None)
            if url:
                import httpx

                async with httpx.AsyncClient(timeout=120) as http:
                    fetched = await http.get(url)
                    fetched.raise_for_status()
                    failed = False
                    return fetched.content
            raise AIServiceError("Image edit response contained neither b64_json nor url")
        finally:
            self._record(
                kind="image",
                purpose="image_edit",
                model=self.settings.image_model,
                started=started,
                retries=retries,
                failed=failed,
                provider="openai",
            )
            if metrics:
                metrics.call_finished()

    async def _image_edit_azure_openai(
        self, *, prompt: str, image: bytes, size: str | None, phase: str
    ) -> bytes:
        """Same `images.edit` call as `_image_edit_openai`, against the
        Azure-hosted GPT-Image-2.5-Sunburst deployment instead (see
        `_image_azure_openai_client`/`_image_azure_openai` above for why
        the plain SDK client applies unchanged here)."""
        import io

        started = time.perf_counter()
        metrics = current_metrics()
        if metrics:
            metrics.call_started()

        async def call():
            client, deployment = self._image_azure_openai_client()
            source = io.BytesIO(image)
            source.name = "original.png"
            return await client.images.edit(
                model=deployment,
                image=source,
                prompt=prompt,
                n=1,
                size=size or self.settings.image_size,
            )

        retries = 0
        failed = True
        try:
            response, retries = await self._with_retries("image_edit", phase, call)
            item = response.data[0]
            b64 = getattr(item, "b64_json", None)
            if b64:
                failed = False
                return base64.b64decode(b64)
            url = getattr(item, "url", None)
            if url:
                import httpx

                async with httpx.AsyncClient(timeout=120) as http:
                    fetched = await http.get(url)
                    fetched.raise_for_status()
                    failed = False
                    return fetched.content
            raise AIServiceError("Image edit response contained neither b64_json nor url")
        finally:
            self._record(
                kind="image",
                purpose="image_edit",
                model="gpt-image-2.5-sunburst",
                started=started,
                retries=retries,
                failed=failed,
                provider="azure_openai",
            )
            if metrics:
                metrics.call_finished()

    async def _image_edit_azure(
        self, *, prompt: str, image: bytes, size: str | None, phase: str
    ) -> bytes:
        """FLUX.2-flex's documented reference-image edit workflow - see
        app.services.azure_image_provider.edit_image for the actual HTTP
        call (same provider endpoint as generation, a different request
        shape - see that function's own docstring, verified against the
        official Microsoft docs). `purpose="image_edit"` (not "image")
        keeps editing and generation usage distinguishable in the recorded
        call metrics, per this feature's own cost-tracking requirement."""
        started = time.perf_counter()
        metrics = current_metrics()
        if metrics:
            metrics.call_started()
        failed = False
        try:
            return await azure_image_provider.edit_image(
                prompt=prompt, image=image, settings=self.settings
            )
        except Exception:
            failed = True
            raise
        finally:
            self._record(
                kind="image",
                purpose="image_edit",
                model="FLUX.2-flex",
                started=started,
                retries=0,
                failed=failed,
                provider="azure",
            )
            if metrics:
                metrics.call_finished()

    async def _image_edit_azure_mai(
        self, *, prompt: str, image: bytes, size: str | None, phase: str
    ) -> bytes:
        """MAI-Image-2.6's documented image-edit endpoint - see
        app.services.azure_mai_image_provider.edit_image for the actual
        HTTP call (multipart, a real file upload of `image` - see that
        function's own docstring, verified against the official Microsoft
        docs). `purpose="image_edit"` (not "image") keeps editing and
        generation usage distinguishable in the recorded call metrics."""
        started = time.perf_counter()
        metrics = current_metrics()
        if metrics:
            metrics.call_started()
        failed = False
        try:
            return await azure_mai_image_provider.edit_image(
                prompt=prompt, image=image, settings=self.settings
            )
        except Exception:
            failed = True
            raise
        finally:
            self._record(
                kind="image",
                purpose="image_edit",
                model="MAI-Image-2.6",
                started=started,
                retries=0,
                failed=failed,
                provider="azure_mai",
            )
            if metrics:
                metrics.call_finished()

    # --- embeddings ----------------------------------------------------------
    def _embedding_client(self, model_override: str | None) -> tuple[Any, str, str]:
        """(client, api_model_name, provider) for an embedding call.

        The Azure embedding deployment (`azure_embedding_*`) wins whenever
        it's fully configured - matches `_client_for`'s own "all fields
        required together, validated at call time" contract, but for a
        single optional resource rather than a required lookup table: an
        incompletely-configured Azure embedding deployment (e.g. endpoint
        set but key blank) falls back to the direct OpenAI client rather
        than raising, since (unlike the three Azure TEXT models, which are
        the only way to reach those models at all) embeddings already have
        a working, pre-existing fallback path that must keep working
        unattended. `model_override` (an explicit caller-supplied logical
        model name) only ever applies to that OpenAI fallback - once Azure
        is active the DEPLOYMENT name is what the API call's `model` field
        must carry (see `_client_for`'s own docstring on deployment vs
        logical names), not whatever logical name a caller happened to
        pass."""
        endpoint = self.settings.azure_embedding_endpoint
        api_key = self.settings.azure_embedding_api_key
        deployment = self.settings.azure_embedding_deployment
        if endpoint.strip() and api_key.strip() and deployment.strip():
            if endpoint not in self._azure_clients:
                try:
                    from openai import AsyncOpenAI
                except ImportError as exc:  # pragma: no cover
                    raise AIServiceError("The `openai` package is not installed") from exc
                self._azure_clients[endpoint] = AsyncOpenAI(
                    base_url=endpoint,
                    api_key=api_key,
                    timeout=self.settings.request_timeout,
                    max_retries=0,  # we handle retries ourselves
                )
            return self._azure_clients[endpoint], deployment, "azure"
        return self.client, model_override or self.settings.embedding_model, "openai"

    async def embed(
        self, *, texts: list[str], model: str | None = None, phase: str = "embedding"
    ) -> list[list[float]]:
        if not texts:
            return []
        client, model_name, provider = self._embedding_client(model)
        started = time.perf_counter()
        metrics = current_metrics()
        if metrics:
            metrics.call_started()

        usage: Any = None

        async def call():
            nonlocal usage
            kwargs: dict[str, Any] = {"model": model_name, "input": texts}
            if provider == "azure":
                # text-embedding-3-* supports truncating its native output to
                # a smaller width - requested here so the EXISTING pgvector
                # column width (embedding_dimensions) never needs a new
                # migration just to switch providers (see that setting's own
                # docstring). Only requested for Azure: the pre-existing
                # direct-OpenAI path is left byte-for-byte unchanged so an
                # existing deployment's behaviour never shifts underneath it.
                kwargs["dimensions"] = self.settings.embedding_dimensions
            response = await client.embeddings.create(**kwargs)
            usage = getattr(response, "usage", None)
            return response

        retries = 0
        failed = True
        try:
            response, retries = await self._with_retries("embed", phase, call)
            # The API guarantees `data` is returned in the same order as `input`.
            vectors = [item.embedding for item in response.data]
            failed = False
            return vectors
        finally:
            self._record(
                kind="embedding",
                purpose="embedding",
                model=model_name,
                started=started,
                retries=retries,
                usage=usage,
                failed=failed,
                provider=provider,
            )
            if metrics:
                metrics.call_finished()


# ---------------------------------------------------------------------------
# factory
# ---------------------------------------------------------------------------

_client: AIClient | None = None


def get_ai_client() -> AIClient:
    global _client
    if _client is None:
        settings = get_settings()
        if settings.use_mock_ai:
            from app.services.mock_ai import MockAIClient

            reason = "MOCK_OPENAI=true" if settings.mock_openai else "no OPENAI_API_KEY set"
            log.warning("Using the offline mock AI client (%s).", reason)
            _client = MockAIClient(settings)
        else:
            _client = OpenAIClient(settings)
    return _client


def set_ai_client(client: AIClient | None) -> None:
    """Dependency injection hook for tests."""
    global _client
    _client = client
