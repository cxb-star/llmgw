"""openai_compat 适配器测试（用 httpx.MockTransport，不联网）。"""

import httpx
import pytest

from llmgw.config import DeploymentCfg
from llmgw.models import ChatRequest, Message
from llmgw.providers.base import ProviderError
from llmgw.providers.openai_compat import OpenAICompatProvider


def _req() -> ChatRequest:
    return ChatRequest(task="t", messages=[Message(role="user", content="hi")])


def _dep() -> DeploymentCfg:
    return DeploymentCfg(id="d1", provider="pa", model="m1")


def _provider(handler) -> OpenAICompatProvider:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return OpenAICompatProvider(base_url="https://example.invalid/v1", client=client)


def test_success_maps_text_and_usage() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "你好"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
                "model": "m1",
            },
        )

    r = _provider(handler).call(_dep(), _req(), timeout_s=30)
    assert r.text == "你好"
    assert r.usage.input_tokens == 10
    assert r.usage.output_tokens == 2
    assert r.model == "m1"


def test_json_mode_sends_response_format() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.read().decode()
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "{}"}}],
                "usage": {},
                "model": "m1",
            },
        )

    req = ChatRequest(
        task="t",
        messages=[Message(role="user", content="hi")],
        response_format="json",
    )
    _provider(handler).call(_dep(), req, timeout_s=30)
    assert '"response_format"' in captured["body"]
    assert '"json_object"' in captured["body"]


def test_429_maps_to_rate_limit_with_retry_after() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429, headers={"Retry-After": "5"}, json={"error": {"message": "rate limited"}}
        )

    with pytest.raises(ProviderError) as ei:
        _provider(handler).call(_dep(), _req(), timeout_s=30)
    assert ei.value.failure.kind == "rate_limit"
    assert ei.value.failure.status == 429
    assert ei.value.failure.retry_after_s == 5.0


def test_500_maps_to_server() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": {"message": "boom"}})

    with pytest.raises(ProviderError) as ei:
        _provider(handler).call(_dep(), _req(), timeout_s=30)
    assert ei.value.failure.kind == "server"


def test_context_window_body_overrides_status() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"error": {"message": "maximum context length exceeded"}}
        )

    with pytest.raises(ProviderError) as ei:
        _provider(handler).call(_dep(), _req(), timeout_s=30)
    assert ei.value.failure.kind == "context_window"


def test_timeout_maps_to_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    with pytest.raises(ProviderError) as ei:
        _provider(handler).call(_dep(), _req(), timeout_s=30)
    assert ei.value.failure.kind == "timeout"
