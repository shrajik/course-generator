"""Azure-hosted GPT-Image-2.5-Sunburst image provider
(`OpenAIClient._image_azure_openai`/`_image_edit_azure_openai`, provider
value "azure_openai").

Unlike FLUX.2-flex/MAI-Image-2.6 (raw httpx, their own custom request/auth
shape), this provider reaches an Azure resource through the documented
`/openai/v1` compatibility endpoint, which Microsoft's own docs say works
with the PLAIN `AsyncOpenAI` SDK client unmodified - so there is no
dedicated httpx-based provider module to exercise with `httpx.MockTransport`
the way test_azure_mai_image_provider.py does. Instead:
  - `_image_azure_openai_client`'s own required-together validation is
    tested directly (no network, no SDK involved yet).
  - `OpenAIClient.image()`/`image_edit()`'s provider dispatch is tested the
    same way test_azure_mai_image_provider.py tests MAI's dispatch -
    monkeypatching the real methods.
  - One end-to-end test per generate/edit stubs `_image_azure_openai_client`
    to return a fake SDK-shaped client (an object with an async
    `images.generate`/`images.edit`), so `_image_azure_openai`'s own body
    (not just the dispatch shell) is exercised against a realistic response
    shape - matching the real `openai` SDK's attribute-access response
    objects, never a dict.
"""

from __future__ import annotations

import base64
import types

import pytest

from app.core.config import Settings
from app.core.errors import AIServiceError
from app.services.openai_service import OpenAIClient

_FAKE_KEY = "test-fake-azure-gpt25-sunburst-key-not-real"
_ENDPOINT = "https://example-resource.services.ai.azure.test/openai/v1"
_DEPLOYMENT = "my-gpt-image-25-sunburst-deployment"
_PNG_BYTES = b"\x89PNG\r\n\x1a\nnot a real png, just test bytes"


def _settings(**overrides) -> Settings:
    values = {
        "image_provider": "azure_openai",
        "azure_gpt25_sunburst_endpoint": _ENDPOINT,
        "azure_gpt25_sunburst_api_key": _FAKE_KEY,
        "azure_gpt25_sunburst_deployment": _DEPLOYMENT,
    }
    values.update(overrides)
    return Settings(**values)


def _fake_image_item(data: bytes = _PNG_BYTES):
    """An attribute-access object shaped like the real `openai` SDK's
    response item (`.b64_json`), never a dict - `_image_azure_openai`'s own
    code reads it via `getattr(item, "b64_json", None)`."""
    return types.SimpleNamespace(b64_json=base64.b64encode(data).decode("ascii"), url=None)


class _FakeImagesAPI:
    def __init__(self, data: bytes = _PNG_BYTES):
        self._data = data
        self.generate_calls: list[dict] = []
        self.edit_calls: list[dict] = []

    async def generate(self, **kwargs):
        self.generate_calls.append(kwargs)
        return types.SimpleNamespace(data=[_fake_image_item(self._data)])

    async def edit(self, **kwargs):
        self.edit_calls.append(kwargs)
        return types.SimpleNamespace(data=[_fake_image_item(self._data)])


class _FakeAzureOpenAISDKClient:
    def __init__(self, data: bytes = _PNG_BYTES):
        self.images = _FakeImagesAPI(data)


# ---------------------------------------------------------------------------
# _image_azure_openai_client - required-together validation
# ---------------------------------------------------------------------------


def test_missing_endpoint_fails_clearly_without_any_request():
    client = OpenAIClient(_settings(azure_gpt25_sunburst_endpoint=""))
    with pytest.raises(AIServiceError, match="AZURE_GPT25_SUNBURST_ENDPOINT"):
        client._image_azure_openai_client()


def test_missing_api_key_fails_clearly_without_any_request():
    client = OpenAIClient(_settings(azure_gpt25_sunburst_api_key=""))
    with pytest.raises(AIServiceError, match="AZURE_GPT25_SUNBURST_API_KEY"):
        client._image_azure_openai_client()


def test_missing_deployment_fails_clearly_without_any_request():
    client = OpenAIClient(_settings(azure_gpt25_sunburst_deployment=""))
    with pytest.raises(AIServiceError, match="AZURE_GPT25_SUNBURST_DEPLOYMENT"):
        client._image_azure_openai_client()


def test_client_is_cached_per_endpoint():
    client = OpenAIClient(_settings())
    first, deployment_1 = client._image_azure_openai_client()
    second, deployment_2 = client._image_azure_openai_client()
    assert first is second  # same AsyncOpenAI instance reused, not rebuilt per call
    assert deployment_1 == deployment_2 == _DEPLOYMENT


# ---------------------------------------------------------------------------
# OpenAIClient.image() / image_edit() provider dispatch
# ---------------------------------------------------------------------------


async def test_image_provider_azure_openai_uses_the_azure_openai_implementation(monkeypatch):
    client = OpenAIClient(_settings())
    called = {"openai": False, "azure": False, "azure_mai": False, "azure_openai": False}

    async def fake_openai(**_kwargs):
        called["openai"] = True
        return b"openai-bytes"

    async def fake_azure(**_kwargs):
        called["azure"] = True
        return b"azure-bytes"

    async def fake_azure_mai(**_kwargs):
        called["azure_mai"] = True
        return b"azure-mai-bytes"

    async def fake_azure_openai(**_kwargs):
        called["azure_openai"] = True
        return b"azure-openai-bytes"

    monkeypatch.setattr(client, "_image_openai", fake_openai)
    monkeypatch.setattr(client, "_image_azure", fake_azure)
    monkeypatch.setattr(client, "_image_azure_mai", fake_azure_mai)
    monkeypatch.setattr(client, "_image_azure_openai", fake_azure_openai)

    result = await client.image(prompt="p")
    assert result == b"azure-openai-bytes"
    assert called == {"openai": False, "azure": False, "azure_mai": False, "azure_openai": True}


async def test_image_provider_param_azure_openai_overrides_the_configured_default(monkeypatch):
    """This is exactly how ImageService routes a textbook-style illustration
    - `provider="azure_openai"` passed per-call, regardless of the
    configured `image_provider` default, and never mutating settings."""
    settings = Settings(image_provider="openai", openai_api_key="test-fake-openai-key")
    client = OpenAIClient(settings)

    called = {"openai": False, "azure_openai": False}

    async def fake_openai(**_kwargs):
        called["openai"] = True
        return b"openai-bytes"

    async def fake_azure_openai(**_kwargs):
        called["azure_openai"] = True
        return b"azure-openai-bytes"

    monkeypatch.setattr(client, "_image_openai", fake_openai)
    monkeypatch.setattr(client, "_image_azure_openai", fake_azure_openai)

    result = await client.image(prompt="p", provider="azure_openai")
    assert result == b"azure-openai-bytes"
    assert called == {"openai": False, "azure_openai": True}
    assert settings.image_provider == "openai"  # untouched


async def test_unsupported_image_provider_error_message_lists_azure_openai(monkeypatch):
    settings = Settings(image_provider="not-a-real-provider")
    client = OpenAIClient(settings)

    async def fail_if_called(**_kwargs):
        raise AssertionError("should never be called for an unsupported provider")

    monkeypatch.setattr(client, "_image_openai", fail_if_called)
    monkeypatch.setattr(client, "_image_azure", fail_if_called)
    monkeypatch.setattr(client, "_image_azure_mai", fail_if_called)
    monkeypatch.setattr(client, "_image_azure_openai", fail_if_called)

    with pytest.raises(AIServiceError, match="azure_openai"):
        await client.image(prompt="p")


async def test_azure_openai_failure_is_never_silently_retried_against_plain_openai(monkeypatch):
    """When the Azure GPT-Image-2.5-Sunburst deployment fails (after its own
    bounded retries), the error propagates - it must never silently fall
    through to a different provider and spend credits there instead."""
    client = OpenAIClient(_settings())

    async def failing_azure_openai(**_kwargs):
        raise AIServiceError("Azure GPT-Image-2.5-Sunburst request failed: simulated failure")

    async def fail_if_called(**_kwargs):
        raise AssertionError("plain OpenAI path must never be used as a silent fallback")

    monkeypatch.setattr(client, "_image_azure_openai", failing_azure_openai)
    monkeypatch.setattr(client, "_image_openai", fail_if_called)

    with pytest.raises(AIServiceError, match="simulated failure"):
        await client.image(prompt="p")


async def test_image_edit_provider_azure_openai_uses_the_azure_openai_edit_implementation(monkeypatch):
    client = OpenAIClient(_settings())
    called = {"openai": False, "azure_openai": False}

    async def fake_openai(**_kwargs):
        called["openai"] = True
        return b"openai-bytes"

    async def fake_azure_openai(**_kwargs):
        called["azure_openai"] = True
        return b"azure-openai-edited-bytes"

    monkeypatch.setattr(client, "_image_edit_openai", fake_openai)
    monkeypatch.setattr(client, "_image_edit_azure_openai", fake_azure_openai)

    result = await client.image_edit(prompt="fix it", image=_PNG_BYTES)
    assert result == b"azure-openai-edited-bytes"
    assert called == {"openai": False, "azure_openai": True}


# ---------------------------------------------------------------------------
# _image_azure_openai / _image_edit_azure_openai - real body, fake SDK client
# ---------------------------------------------------------------------------


async def test_image_azure_openai_calls_the_sdk_with_the_deployment_name_and_decodes_the_result(monkeypatch):
    """The deployment name (not a logical/literal model string) must be the
    `model` field on the real request - same contract every other Azure
    provider in this codebase enforces."""
    client = OpenAIClient(_settings())
    fake_client = _FakeAzureOpenAISDKClient()
    monkeypatch.setattr(client, "_image_azure_openai_client", lambda: (fake_client, _DEPLOYMENT))

    result = await client._image_azure_openai(prompt="a labelled diagram", size="1024x1024", phase="image")

    assert result == _PNG_BYTES
    assert len(fake_client.images.generate_calls) == 1
    call = fake_client.images.generate_calls[0]
    assert call["model"] == _DEPLOYMENT
    assert call["prompt"] == "a labelled diagram"
    assert call["size"] == "1024x1024"
    assert call["n"] == 1


async def test_image_edit_azure_openai_sends_the_real_image_bytes_and_decodes_the_result(monkeypatch):
    client = OpenAIClient(_settings())
    fake_client = _FakeAzureOpenAISDKClient()
    monkeypatch.setattr(client, "_image_azure_openai_client", lambda: (fake_client, _DEPLOYMENT))

    result = await client._image_edit_azure_openai(
        prompt="fix the label", image=_PNG_BYTES, size="1024x1024", phase="image"
    )

    assert result == _PNG_BYTES
    assert len(fake_client.images.edit_calls) == 1
    call = fake_client.images.edit_calls[0]
    assert call["model"] == _DEPLOYMENT
    assert call["prompt"] == "fix the label"
    assert call["image"].read() == _PNG_BYTES  # the real original bytes, never a URL/description
