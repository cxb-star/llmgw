"""重试循环测试（v2 §10.1：等待时间 / 重试换部署 / 单部署重试 / SDK 重试为 0）。"""

import pytest

from llmgw.config import RouterCfg
from llmgw.gateway import Gateway
from llmgw.models import ChatRequest, FailureInfo, Message
from llmgw.providers.fake import FakeProvider
from llmgw.resilience import AllModelsFailed, FakeClock
from llmgw.store import Store


def _req() -> ChatRequest:
    return ChatRequest(task="_default", messages=[Message(role="user", content="hi")])


def _gw(build, tmp_path, groups, fake, router=None, clock=None) -> Gateway:
    cfg = build.cfg(groups, router=router)
    return Gateway(
        cfg,
        providers={"fake": fake},
        store=Store(tmp_path / "t.db"),
        clock=clock or FakeClock(),
    )


def test_retry_switches_to_other_deployment(build, tmp_path) -> None:
    groups = {
        "cheap": [build.dep("cheap-a", weight=1), build.dep("cheap-b", weight=0)],
    }
    fake = FakeProvider()
    fake.script("cheap-a", first=FailureInfo(kind="server", status=500))
    gw = _gw(build, tmp_path, groups, fake)

    resp = gw.chat(_req())

    assert resp.final_deployment_id == "cheap-b"
    assert len(resp.attempts) == 2
    assert resp.attempts[0].deployment_id == "cheap-a"
    assert resp.attempts[0].ok is False
    assert resp.attempts[1].deployment_id == "cheap-b"
    assert resp.attempts[1].ok is True
    assert resp.fallback_used is False
    assert fake.call_count == 2  # 没有隐藏的 SDK 重试


def test_single_deployment_obeys_retry_after(build, tmp_path) -> None:
    groups = {"cheap": [build.dep("cheap-a")]}
    router = RouterCfg(retry_policy={"rate_limit": 3})
    fake = FakeProvider()
    fake.script(
        "cheap-a",
        outcomes=[FailureInfo(kind="rate_limit", status=429, retry_after_s=2.0), None],
    )
    clock = FakeClock()
    gw = _gw(build, tmp_path, groups, fake, router=router, clock=clock)

    resp = gw.chat(_req())

    assert resp.final_deployment_id == "cheap-a"
    assert len(resp.attempts) == 2
    assert clock.sleeps == pytest.approx([2.0])
    assert resp.attempts[0].wait_before_next_s == 2.0


def test_call_count_equals_attempts_on_total_failure(build, tmp_path) -> None:
    groups = {"cheap": [build.dep("cheap-a")]}
    router = RouterCfg(retry_policy={"server": 0})
    fake = FakeProvider()
    fake.script("cheap-a", outcomes=[FailureInfo(kind="server", status=500)] * 5)
    gw = _gw(build, tmp_path, groups, fake, router=router)

    with pytest.raises(AllModelsFailed) as ei:
        gw.chat(_req())

    assert fake.call_count == len(ei.value.attempts) == 1
