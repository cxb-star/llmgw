"""decide() 全表测试（v2 §10.1：9 条规则，每条至少一个命中与一个不命中用例）。"""

from llmgw.config import RouterCfg
from llmgw.models import FailureInfo
from llmgw.resilience import decide


def _d(kind: str, **kw) -> FailureInfo:
    return FailureInfo(kind=kind, **kw)


def _router(**kw) -> RouterCfg:
    return RouterCfg(**kw)


# 规则 1：context_window 且配置了专用 fallback → fallback
def test_rule1_context_window_with_fallback() -> None:
    d = decide(
        _d("context_window"), group_size=2, healthy_left=1, retry_n=0,
        remaining_s=10, router=_router(), has_context_window_fallback=True,
    )
    assert d.action == "fallback"


# 规则 1 不命中 / 规则 3：没有专用 fallback → raise
def test_rule3_context_window_without_fallback_raises() -> None:
    d = decide(
        _d("context_window"), group_size=2, healthy_left=1, retry_n=0,
        remaining_s=10, router=_router(),
    )
    assert d.action == "raise"


# 规则 2：content_policy 且配置了专用 fallback → fallback
def test_rule2_content_policy_with_fallback() -> None:
    d = decide(
        _d("content_policy"), group_size=2, healthy_left=1, retry_n=0,
        remaining_s=10, router=_router(), has_content_policy_fallback=True,
    )
    assert d.action == "fallback"


# 规则 2 不命中 / 规则 3
def test_rule3_content_policy_without_fallback_raises() -> None:
    d = decide(
        _d("content_policy"), group_size=2, healthy_left=1, retry_n=0,
        remaining_s=10, router=_router(),
    )
    assert d.action == "raise"


# 规则 4：bad_request / not_found → raise（即使还有健康部署）
def test_rule4_bad_request_raises_even_with_healthy_left() -> None:
    d = decide(
        _d("bad_request", status=400), group_size=3, healthy_left=2, retry_n=0,
        remaining_s=10, router=_router(),
    )
    assert d.action == "raise"


def test_rule4_not_found_raises() -> None:
    d = decide(
        _d("not_found", status=404), group_size=3, healthy_left=2, retry_n=0,
        remaining_s=10, router=_router(),
    )
    assert d.action == "raise"


def test_rule4_miss_server_retries() -> None:
    d = decide(
        _d("server", status=500), group_size=3, healthy_left=2, retry_n=0,
        remaining_s=10, router=_router(),
    )
    assert d.action == "retry"


# 规则 5：auth 且组内只有一个部署 → fallback
def test_rule5_auth_single_deployment_falls_back() -> None:
    d = decide(
        _d("auth", status=401), group_size=1, healthy_left=0, retry_n=0,
        remaining_s=10, router=_router(retry_policy={"auth": 5}),
    )
    assert d.action == "fallback"


# 规则 5 不命中：auth 但组内有 2 个部署，且 auth 还有重试额度 → retry（换另一把 key）
def test_rule5_auth_multi_deployment_retries() -> None:
    d = decide(
        _d("auth", status=401), group_size=2, healthy_left=1, retry_n=0,
        remaining_s=10, router=_router(retry_policy={"auth": 5}),
    )
    assert d.action == "retry"


# 规则 6：没有别的可换且当前部署已冷却 → fallback
def test_rule6_no_other_and_current_cooled_falls_back() -> None:
    d = decide(
        _d("server", status=500), group_size=1, healthy_left=0, retry_n=0,
        remaining_s=10, router=_router(), can_retry_current=False,
    )
    assert d.action == "fallback"


# 规则 6 不命中：没有别的可换，但当前部署还能再试 → retry（单部署重试）
def test_rule6_no_other_but_current_retryable_retries() -> None:
    d = decide(
        _d("server", status=500), group_size=1, healthy_left=0, retry_n=0,
        remaining_s=10, router=_router(), can_retry_current=True,
    )
    assert d.action == "retry"


# 规则 7：重试次数用尽 → fallback
def test_rule7_retries_exhausted_falls_back() -> None:
    d = decide(
        _d("server", status=500), group_size=2, healthy_left=1, retry_n=2,
        remaining_s=10, router=_router(num_retries=2),
    )
    assert d.action == "fallback"


def test_rule7_miss_with_budget_retries() -> None:
    d = decide(
        _d("server", status=500), group_size=2, healthy_left=1, retry_n=1,
        remaining_s=10, router=_router(num_retries=2),
    )
    assert d.action == "retry"


# 规则 8：剩余 deadline 不足以再等一次 → fallback
def test_rule8_no_time_left_falls_back() -> None:
    d = decide(
        _d("rate_limit", status=429, retry_after_s=30), group_size=2, healthy_left=0,
        retry_n=0, remaining_s=5, router=_router(),
    )
    assert d.action == "fallback"


def test_rule8_miss_enough_time_retries() -> None:
    d = decide(
        _d("rate_limit", status=429, retry_after_s=2), group_size=2, healthy_left=0,
        retry_n=0, remaining_s=10, router=_router(),
    )
    assert d.action == "retry"
    assert d.wait_s == 2.0


# 规则 9：其它 → retry，并算出 wait_s
def test_rule9_retry_with_wait() -> None:
    d = decide(
        _d("server", status=500), group_size=1, healthy_left=0, retry_n=0,
        remaining_s=10, router=_router(),
    )
    assert d.action == "retry"
    assert d.wait_s > 0
