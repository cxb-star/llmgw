"""Anthropic Messages API 适配器。

usage 归一化（v2 §6.3）：Anthropic 的 ``input_tokens`` **不含**缓存读取与缓存写入，
三个字段各算各的 → **直接映射，不做减法**：
``input = input_tokens``、``cache_read = cache_read_input_tokens``、
``cache_write = cache_creation_input_tokens``。

实现约束（对照官方 Messages API）：
- ``system`` 是顶层参数，不放在 ``messages`` 里；多条 system 消息合并。
- ``max_tokens`` 必填。
- 必须带 ``anthropic-version`` 头。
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

ANTHROPIC_VERSION = "2023-06-01"


def normalize_anthropic_usage(raw: dict) -> Usage:
    """Anthropic usage 原文 → 统一口径。

    ``input_tokens`` 已是"未命中缓存的输入"，不再减缓存字段。
    """
    return Usage(
        input_tokens=int(raw.get("input_tokens") or 0),
        output_tokens=int(raw.get("output_tokens") or 0),
        cache_read_tokens=int(raw.get("cache_read_input_tokens") or 0),
        cache_write_tokens=int(raw.get("cache_creation_input_tokens") or 0),
    )


def split_system(req: ChatRequest) -> tuple[str | None, list[dict]]:
    """把 system 消息从 messages 里摘出来，返回 (system 文本, 剩余消息)。

    Anthropic 的 messages 只接受 user/assistant，system 必须走顶层参数；
    多条 system 消息按顺序合并。
    """
    system_parts: list[str] = []
    msgs: list[dict] = []
    for m in req.messages:
        if m.role == "system":
            system_parts.append(m.content)
        else:
            msgs.append({"role": m.role, "content": m.content})
    system = "\n\n".join(p for p in system_parts if p) or None
    return system, msgs


class AnthropicProvider:
    kind = "anthropic"

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str = "https://api.anthropic.com",
        client: httpx.Client | None = None,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self._client = client  # 测试可注入 MockTransport

    def call(
        self,
        dep: DeploymentCfg,
        req: ChatRequest,
        timeout_s: float,
        connect_timeout_s: float | None = None,
    ) -> ProviderResult:
        url = f"{self.base_url}/v1/messages"
        system, messages = split_system(req)
        payload: dict = {
            "model": dep.model,
            "max_tokens": req.max_tokens,
            "messages": messages,
            "temperature": req.temperature,
        }
        if system is not None:
            payload["system"] = system

        headers = {
            "Content-Type": "application/json",
            "anthropic-version": ANTHROPIC_VERSION,
        }
        if self.api_key:
            headers["x-api-key"] = self.api_key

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
        text = _join_text_blocks(data.get("content") or [])
        usage = normalize_anthropic_usage(data.get("usage") or {})
        model = data.get("model", dep.model)
        return ProviderResult(text=text, usage=usage, model=model)


def _join_text_blocks(blocks: list[dict]) -> str:
    """Anthropic 返回 content 块数组；只取 text 块，按顺序拼接。"""
    return "".join(
        b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"
    )


def _parse_retry_after(resp: httpx.Response) -> float | None:
    h = resp.headers.get("Retry-After")
    if not h:
        return None
    try:
        return float(h)
    except ValueError:
        return None  # HTTP-date 不解析
