"""Anthropic 适配器：usage 归一化夹具 + 请求构造 + 错误分类（不联网）。"""

import json
from pathlib import Path

import httpx
import pytest

from llmgw.config import DeploymentCfg
from llmgw.models import ChatRequest, Message
from llmgw.providers.anthropic import (
    AnthropicProvider,
    normalize_anthropic_usage,
    split_system,
)
from llmgw.providers.base import ProviderError

FIX = Path(__file__).parent / "fixtures" / "usage_anthropic.json"


def _fx() -> dict:
    return json.loads(FIX.read_text(encoding="utf-8"))


def _dep() -> DeploymentCfg:
    return DeploymentCfg(id="strong-a", provider="anthropic", model="claude-test")


def _provider(handler) -> AnthropicProvider:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return AnthropicProvider(api_key="sk-test", client=client)


# ---------------- usage 归一化（3 份夹具）----------------


@pytest.mark.parametrize(
    ("raw_key", "norm_key"),
    [
        ("no_cache", "normalized_no_cache"),
        ("cache_write", "normalized_cache_write"),
        ("full_cache_read", "normalized_full_cache_read"),
    ],
)
def test_usage_fixtures_match_hand_calculation(raw_key: str, norm_key: str) -> None:
    fx = _fx()
    u = normalize_anthropic_usage(fx[raw_key])
    expected = fx[norm_key]
    assert u.input_tokens == expected["input_tokens"]
    assert u.output_tokens == expected["output_tokens"]
    assert u.cache_read_tokens == expected["cache_read_tokens"]
    assert u.cache_write_tokens == expected["cache_write_tokens"]
    # 不变式
    assert u.total_input_tokens == u.input_tokens + u.cache_read_tokens + u.cache_write_tokens


def test_usage_does_not_subtract_cache() -> None:
    """Anthropic 的 input_tokens 不含缓存，若做减法会把 input 算成负数。"""
    u = normalize_anthropic_usage(
        {"input_tokens": 8, "output_tokens": 1, "cache_read_input_tokens": 2048}
    )
    assert u.input_tokens == 8
    assert u.cache_read_tokens == 2048


def test_usage_missing_fields_default_zero() -> None:
    u = normalize_anthropic_usage({})
    assert u.total_input_tokens == 0 and u.output_tokens == 0


# ---------------- 请求构造 ----------------


def test_system_message_hoisted_to_top_level() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.read())
        captured["headers"] = dict(request.headers)
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 5, "output_tokens": 1},
                "model": "claude-test",
            },
        )

    req = ChatRequest(
        task="t",
        messages=[
            Message(role="system", content="你是助手"),
            Message(role="system", content="只答中文"),
            Message(role="user", content="hi"),
        ],
        max_tokens=64,
    )
    _provider(handler).call(_dep(), req, timeout_s=30)

    body = captured["body"]
    assert body["system"] == "你是助手\n\n只答中文"
    assert [m["role"] for m in body["messages"]] == ["user"]
    assert body["max_tokens"] == 64
    assert body["model"] == "claude-test"
    assert captured["headers"]["anthropic-version"] == "2023-06-01"
    assert captured["headers"]["x-api-key"] == "sk-test"


def test_split_system_without_system_message() -> None:
    req = ChatRequest(task="t", messages=[Message(role="user", content="hi")])
    system, msgs = split_system(req)
    assert system is None
    assert msgs == [{"role": "user", "content": "hi"}]


def test_content_blocks_are_joined() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "content": [
                    {"type": "text", "text": "你好"},
                    {"type": "tool_use", "id": "x"},
                    {"type": "text", "text": "世界"},
                ],
                "usage": {"input_tokens": 3, "output_tokens": 2},
                "model": "claude-test",
            },
        )

    r = _provider(handler).call(
        _dep(), ChatRequest(task="t", messages=[Message(role="user", content="hi")]), 30
    )
    assert r.text == "你好世界"


# ---------------- 错误分类 ----------------


def test_429_maps_to_rate_limit_with_retry_after() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": "20"},
            json={"type": "error", "error": {"type": "rate_limit_error"}},
        )

    with pytest.raises(ProviderError) as ei:
        _provider(handler).call(
            _dep(), ChatRequest(task="t", messages=[Message(role="user", content="x")]), 30
        )
    assert ei.value.failure.kind == "rate_limit"
    assert ei.value.failure.retry_after_s == 20.0


def test_401_maps_to_auth() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "invalid x-api-key"}})

    with pytest.raises(ProviderError) as ei:
        _provider(handler).call(
            _dep(), ChatRequest(task="t", messages=[Message(role="user", content="x")]), 30
        )
    assert ei.value.failure.kind == "auth"


def test_prompt_too_long_maps_to_context_window() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"error": {"message": "prompt is too long: 300000 tokens > 200000 maximum"}}
        )

    with pytest.raises(ProviderError) as ei:
        _provider(handler).call(
            _dep(), ChatRequest(task="t", messages=[Message(role="user", content="x")]), 30
        )
    assert ei.value.failure.kind == "context_window"


def test_timeout_maps_to_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    with pytest.raises(ProviderError) as ei:
        _provider(handler).call(
            _dep(), ChatRequest(task="t", messages=[Message(role="user", content="x")]), 30
        )
    assert ei.value.failure.kind == "timeout"