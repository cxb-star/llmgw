"""compute_wait() 测试（v2 §3.3 / §10.1）。"""

from llmgw.config import RetryWaitCfg
from llmgw.models import FailureInfo
from llmgw.resilience import compute_wait

CFG = RetryWaitCfg(base_s=0.5, max_s=8.0, jitter_s=0.75, retry_after_cap_s=60)


def test_healthy_left_means_no_wait() -> None:
    assert compute_wait(FailureInfo(kind="server"), healthy_left=1, retry_n=0, wait_cfg=CFG) == 0.0


def test_retry_after_is_obeyed() -> None:
    info = FailureInfo(kind="rate_limit", retry_after_s=12.0)
    assert compute_wait(info, healthy_left=0, retry_n=0, wait_cfg=CFG) == 12.0


def test_retry_after_is_capped() -> None:
    info = FailureInfo(kind="rate_limit", retry_after_s=1000.0)
    assert compute_wait(info, healthy_left=0, retry_n=0, wait_cfg=CFG) == 60.0


def test_exponential_backoff_plus_jitter() -> None:
    """0.5 → 1 → 2 → 4 → 8，且结果不小于退避值、不超过退避值 + 抖动。"""
    for retry_n, expected in enumerate([0.5, 1.0, 2.0, 4.0, 8.0, 8.0]):
        for _ in range(20):
            w = compute_wait(FailureInfo(kind="server"), 0, retry_n, CFG)
            assert expected <= w <= expected + CFG.jitter_s


def test_router_retry_after_floor() -> None:
    cfg = RetryWaitCfg(base_s=0.5, max_s=8.0, jitter_s=0.0, router_retry_after_s=1.5)
    assert compute_wait(FailureInfo(kind="server"), healthy_left=0, retry_n=0, wait_cfg=cfg) == 1.5
