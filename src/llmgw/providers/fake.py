"""测试用假厂商：可脚本化返回失败/成功，统计底层调用次数（v2 §10.1）。"""

from __future__ import annotations

from llmgw.config import DeploymentCfg
from llmgw.models import ChatRequest, FailureInfo, Usage
from llmgw.providers.base import ProviderError, ProviderResult


class FakeProvider:
    """不联网、不花钱的假厂商。

    - ``script(dep_id, first=FailureInfo(...))``：第 1 次返回该失败，之后成功。
    - ``script(dep_id, outcomes=[...])``：按顺序消费；元素是 FailureInfo=失败，
      dict(text=..., usage=...) = 成功；耗尽后默认成功。
    - ``call_count`` 统计底层调用次数（验收：== len(attempts)，证明没有隐藏重试）。
    """

    kind = "fake"

    def __init__(self, text: str = "fake response", usage: Usage | None = None) -> None:
        self._default_text = text
        self._default_usage = usage or Usage(input_tokens=1, output_tokens=1)
        self.call_count = 0
        self._queues: dict[str, list] = {}

    def script(
        self,
        dep_id: str,
        *,
        first: FailureInfo | None = None,
        outcomes: list | None = None,
    ) -> None:
        q = list(outcomes or [])
        if first is not None:
            q.insert(0, first)
        self._queues[dep_id] = q

    def call(
        self,
        dep: DeploymentCfg,
        req: ChatRequest,
        timeout_s: float,
        connect_timeout_s: float | None = None,
    ) -> ProviderResult:
        self.call_count += 1
        q = self._queues.get(dep.id, [])
        outcome = q.pop(0) if q else None
        if isinstance(outcome, FailureInfo):
            raise ProviderError(outcome)
        if isinstance(outcome, dict):
            return ProviderResult(
                text=outcome.get("text", self._default_text),
                usage=outcome.get("usage", self._default_usage),
                model=dep.model,
            )
        return ProviderResult(text=self._default_text, usage=self._default_usage, model=dep.model)
