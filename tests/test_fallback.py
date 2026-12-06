"""fallback 遍历测试（v2 §10.1：超长专用 / bad_request / 环 / 深度 / 每跳完整重试）。"""

import sqlite3

import pytest

from llmgw.config import RouterCfg
from llmgw.gateway import Gateway
from llmgw.models import ChatRequest, FailureInfo, Message
from llmgw.providers.base import ProviderError
from llmgw.providers.fake import FakeProvider
from llmgw.resilience import AllModelsFailed, FakeClock
from llmgw.store import Store


def _req() -> ChatRequest:
    return ChatRequest(task="_default", messages=[Message(role="user", content="hi")])


def _gw(build, tmp_path, groups, fake, router, clock=None) -> Gateway:
    return Gateway(
        build.cfg(groups, router=router),
        providers={"fake": fake},
        store=Store(tmp_path / "t.db"),
        clock=clock or FakeClock(),
    )


def test_context_window_goes_straight_to_long_group(build, tmp_path) -> None:
    groups = {
        "cheap": [build.dep("cheap-a", weight=1), build.dep("cheap-b", weight=0)],
        "cheap_long": [build.dep("cheap-long-a")],
    }
    router = RouterCfg(
        context_window_fallbacks={"cheap": build.fb("cheap_long")},
        max_fallbacks=3,
    )
    fake = FakeProvider()
    fake.script("cheap-a", first=FailureInfo(kind="context_window", status=400))
    gw = _gw(build, tmp_path, groups, fake, router)

    resp = gw.chat(_req())

    assert resp.final_group == "cheap_long"
    assert resp.final_deployment_id == "cheap-long-a"
    assert resp.fallback_depth == 1
    assert resp.fallback_used is True
    failed = [a for a in resp.attempts if not a.ok]
    assert len(failed) == 1, "超长不重试，只有 1 条失败记录"
    assert fake.call_count == 2

    conn = sqlite3.connect(str(gw.store.db_path))
    try:
        rows = conn.execute(
            "SELECT kind, src, dst, depth FROM routing_events"
        ).fetchall()
    finally:
        conn.close()
    assert ("fallback", "cheap", "cheap_long", 1) in rows


def test_bad_request_never_falls_back(build, tmp_path) -> None:
    groups = {"cheap": [build.dep("cheap-a")], "backup": [build.dep("backup-a")]}
    router = RouterCfg(fallbacks={"cheap": build.fb("backup")}, max_fallbacks=3)
    fake = FakeProvider()
    fake.script("cheap-a", first=FailureInfo(kind="bad_request", status=400))
    gw = _gw(build, tmp_path, groups, fake, router)

    with pytest.raises(ProviderError) as ei:
        gw.chat(_req())

    assert ei.value.failure.kind == "bad_request"
    assert fake.call_count == 1, "不重试、不换组"

    conn = sqlite3.connect(str(gw.store.db_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM routing_events").fetchone()[0] == 0
    finally:
        conn.close()


def test_fallback_loop_terminates(build, tmp_path) -> None:
    groups = {"a": [build.dep("a1")], "b": [build.dep("b1")]}
    router = RouterCfg(
        fallbacks={"a": build.fb("b"), "b": build.fb("a")},
        max_fallbacks=3,
        retry_policy={"server": 0},
    )
    fake = FakeProvider()
    fake.script("a1", outcomes=[FailureInfo(kind="server", status=500)] * 5)
    fake.script("b1", outcomes=[FailureInfo(kind="server", status=500)] * 5)
    gw = _gw(build, tmp_path, groups, fake, router)

    with pytest.raises(AllModelsFailed) as ei:
        gw.chat(_req())

    assert len(ei.value.attempts) == 2  # a → b，b 的 fallback 指回 a 被 visited 拦住
    assert fake.call_count == 2


def test_fallback_depth_limit(build, tmp_path) -> None:
    groups = {
        "a": [build.dep("a1")],
        "b": [build.dep("b1")],
        "c": [build.dep("c1")],
        "d": [build.dep("d1")],
    }
    router = RouterCfg(
        fallbacks={"a": build.fb("b"), "b": build.fb("c"), "c": build.fb("d")},
        max_fallbacks=2,
        retry_policy={"server": 0},
    )
    fake = FakeProvider()
    for dep_id in ("a1", "b1", "c1", "d1"):
        fake.script(dep_id, outcomes=[FailureInfo(kind="server", status=500)] * 5)
    gw = _gw(build, tmp_path, groups, fake, router)

    with pytest.raises(AllModelsFailed) as ei:
        gw.chat(_req())

    assert len(ei.value.attempts) == 3  # a, b, c；到 d 时超过 max_fallbacks
    assert fake.call_count == 3


def test_each_hop_has_its_own_retries(build, tmp_path) -> None:
    groups = {"cheap": [build.dep("cheap-a")], "backup": [build.dep("backup-a")]}
    router = RouterCfg(
        fallbacks={"cheap": build.fb("backup")},
        max_fallbacks=3,
        num_retries=1,
        retry_policy={"server": 1},
        retry_wait={"base_s": 0.01, "max_s": 0.01, "jitter_s": 0.0},
    )
    fake = FakeProvider()
    fake.script("cheap-a", outcomes=[FailureInfo(kind="server", status=500)] * 4)
    fake.script("backup-a", outcomes=[FailureInfo(kind="server", status=500)] * 4)
    gw = _gw(build, tmp_path, groups, fake, router)

    with pytest.raises(AllModelsFailed) as ei:
        gw.chat(_req())

    hops = [(a.hop, a.retry_n) for a in ei.value.attempts]
    assert hops == [(0, 0), (0, 1), (1, 0), (1, 1)]
    assert fake.call_count == 4
