"""弹性相关异常（重试/超时预算/熔断/冷却逻辑在 T1.5~T1.7 落地）。

T1.4 先落异常类，供 gateway 的"全部失败"路径使用；后续任务卡在这里加实现。
"""

from __future__ import annotations

from llmgw.models import Attempt, FailureInfo


class AllModelsFailed(Exception):
    """一次 chat() 的所有候选组都失败了。"""

    def __init__(self, attempts: list[Attempt]) -> None:
        self.attempts = list(attempts)
        super().__init__(f"所有组都失败了（{len(self.attempts)} 次尝试）")


class DeadlineExceeded(Exception):
    """超出整个 chat() 的 deadline 预算。"""

    def __init__(self, attempts: list[Attempt]) -> None:
        self.attempts = list(attempts)
        super().__init__("超过 deadline 预算")


class AllCooledDown(Exception):
    """组内所有部署都在冷却中。"""

    def __init__(self, group: str, retry_after_s: float) -> None:
        self.group = group
        self.retry_after_s = retry_after_s
        super().__init__(f"组 '{group}' 所有部署都在冷却中（最早 {retry_after_s:.1f}s 后恢复）")


class GiveUp(Exception):
    """单个组放弃重试（交给 fallback 遍历）。"""

    def __init__(self, group: str, failure: FailureInfo) -> None:
        self.group = group
        self.failure = failure
        super().__init__(f"组 '{group}' 放弃：{failure.kind}")
