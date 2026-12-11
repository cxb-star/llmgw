"""Provider 协议 + 错误分类（v2 §3.1）。

适配器把厂商异常 / HTTP 状态翻译成 :class:`~llmgw.models.FailureInfo`，
重试 / fallback / 冷却决策只读 FailureInfo，不再看厂商原始异常。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import httpx

from llmgw.config import DeploymentCfg
from llmgw.models import ChatRequest, FailureInfo, FailureKind, Usage

# 明确的"上下文超长"错误特征（按各厂商文档补充，配测试夹具）
CONTEXT_WINDOW_MARKERS = (
    "context_length_exceeded",
    "maximum context length",
    "context length",
    "too many tokens",
    "requested tokens exceed",
    "prompt is too long",
)

# 明确的"内容安全拦截"特征
CONTENT_POLICY_MARKERS = (
    "content_policy_violation",
    "content management policy",
    "safety system",
    "not allowed by our safety",
)


class ProviderError(Exception):
    """一次厂商调用的失败，携带已翻译好的 FailureInfo。"""

    def __init__(self, failure: FailureInfo, message: str = "") -> None:
        self.failure = failure
        super().__init__(message or _describe(failure))


def _describe(f: FailureInfo) -> str:
    s = f.kind
    if f.status is not None:
        s += f" ({f.status})"
    return s


@dataclass
class ProviderResult:
    """一次成功调用的结果：文本 + 归一化 usage + 实际服务模型。"""

    text: str
    usage: Usage
    model: str
    provider_cost: float | None = None  # 厂商自报成本（美元），None=未报


@runtime_checkable
class Provider(Protocol):
    kind: str

    def call(
        self,
        dep: DeploymentCfg,
        req: ChatRequest,
        timeout_s: float,
        connect_timeout_s: float | None = None,
    ) -> ProviderResult: ...


def build_timeout(total_s: float, connect_s: float | None) -> httpx.Timeout:
    """把"总超时"与"连接超时"拆成 httpx.Timeout。

    ``connect_s`` 必须短于 ``total_s``（配置校验保证），否则连接阶段会吃满整个预算。
    """
    if connect_s is None or connect_s <= 0 or connect_s >= total_s:
        return httpx.Timeout(total_s)
    return httpx.Timeout(total_s, connect=connect_s)


def classify_http_status(status: int) -> FailureKind:
    """把 HTTP 状态码映射到故障类型（v2 §3.1）。"""
    if status == 429:
        return "rate_limit"
    if status == 408:
        return "timeout"
    if status == 409:
        return "server"
    if status in (401, 403):
        return "auth"
    if status == 404:
        return "not_found"
    if status >= 500:
        return "server"
    return "bad_request"


def classify_httpx_exception(exc: BaseException) -> FailureInfo:
    """把 httpx 底层异常映射到 FailureInfo。

    - 超时（含连接超时/读超时）→ timeout
    - 网络错误（连接被拒/重置、读错误）→ server
    - 其它 → unknown（决策按 server 处理，见 v2 §3.1）
    """
    if isinstance(exc, httpx.TimeoutException):
        return FailureInfo(kind="timeout")
    if isinstance(exc, httpx.NetworkError):
        return FailureInfo(kind="server")
    return FailureInfo(kind="unknown")


def classify_error(
    status: int | None,
    body_text: str = "",
    retry_after_s: float | None = None,
) -> FailureInfo:
    """综合状态码 + 响应体，产出 FailureInfo。

    优先级：body 里的上下文超长 / 内容拦截特征 → 状态码 → unknown。
    """
    low = (body_text or "").lower()
    if low:
        if any(m in low for m in CONTEXT_WINDOW_MARKERS):
            return FailureInfo(kind="context_window", status=status, retry_after_s=retry_after_s)
        if any(m in low for m in CONTENT_POLICY_MARKERS):
            return FailureInfo(kind="content_policy", status=status, retry_after_s=retry_after_s)
    if status is None:
        return FailureInfo(kind="unknown", status=None, retry_after_s=retry_after_s)
    return FailureInfo(
        kind=classify_http_status(status), status=status, retry_after_s=retry_after_s
    )
