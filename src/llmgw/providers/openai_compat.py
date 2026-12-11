"""OpenAI 兼容适配器（DeepSeek / Qwen / Moonshot 等，base_url 可换）。

usage 归一化（v2 §6.3）：OpenAI 兼容类的 ``prompt_tokens`` 已含缓存命中，
``cached_tokens`` 是其子集 → 做减法：``input = prompt_tokens - cached``，
``cache_read = cached``。探针 1 实测 DeepSeek 1024+182=1206 对得上。
"""

from __future__ import annotations

import httpx

from llmgw.config import DeploymentCfg
from llmgw.models import ChatRequest, Usage
from llmgw.providers.base import (
    ProviderError,
    ProviderResult,
    build_timeout,
    classify_error,
    classify_httpx_exception,
)


def normalize_openai_usage(raw: dict) -> Usage:
    """把 OpenAI 兼容厂商返回的 usage 原文翻译成统一口径。"""
    prompt = int(raw.get("prompt_tokens") or 0)
    completion = int(raw.get("completion_tokens") or 0)
    details = raw.get("prompt_tokens_details") or {}
    cached = int(details.get("cached_tokens") or 0)
    if not cached:
        # 部分厂商直接给命中数（如 DeepSeek 的 prompt_cache_hit_tokens）
        cached = int(raw.get("prompt_cache_hit_tokens") or 0)
    return Usage(
        input_tokens=prompt - cached,
        output_tokens=completion,
        cache_read_tokens=cached,
        cache_write_tokens=0,
    )


class OpenAICompatProvider:
    kind = "openai_compat"

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._client = client  # 测试可注入 MockTransport；默认用模块级 httpx

    def call(
        self,
        dep: DeploymentCfg,
        req: ChatRequest,
        timeout_s: float,
        connect_timeout_s: float | None = None,
    ) -> ProviderResult:
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": dep.model,
            "messages": [{"role": m.role, "content": m.content} for m in req.messages],
            "temperature": req.temperature,
            "max_tokens": req.max_tokens,
        }
        if req.response_format == "json":
            payload["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        client = self._client or httpx
        try:
            resp = client.post(
                url,
                json=payload,
                headers=headers,
                timeout=build_timeout(timeout_s, connect_timeout_s),
            )
        except httpx.HTTPError as e:
            raise ProviderError(classify_httpx_exception(e)) from e

        if resp.status_code >= 400:
            raise ProviderError(
                classify_error(resp.status_code, resp.text, _parse_retry_after(resp))
            )

        data = resp.json()
        text = data["choices"][0]["message"]["content"]
        usage = normalize_openai_usage(data.get("usage") or {})
        model = data.get("model", dep.model)
        return ProviderResult(
            text=text,
            usage=usage,
            model=model,
            provider_cost=_provider_cost(data, usage),
        )


def _provider_cost(data: dict, usage: Usage) -> float | None:
    """厂商自报成本（若有）。OpenAI 本身不报，但 OpenRouter / 部分网关会带 ``cost``。

    只在 usage 为空时用 ``usage.cost``；否则优先 ``cost`` 字段。
    """
    for candidate in (data.get("cost"), (data.get("usage") or {}).get("cost")):
        if candidate is None:
            continue
        try:
            return float(candidate)
        except (TypeError, ValueError):
            continue
    return None


def _parse_retry_after(resp: httpx.Response) -> float | None:
    h = resp.headers.get("Retry-After")
    if not h:
        return None
    try:
        return float(h)
    except ValueError:
        return None  # HTTP-date 不解析，交给冷却时长上限默认值
