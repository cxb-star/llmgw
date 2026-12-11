"""阶段 B：本地缓存与提示词前缀（plan.md 门 B）。

门 B 验收：
- 命中率可从数据库复算
- 前缀污染检测能被构造用例触发
- 同一提示词两次调用，第二次命中缓存且成本为 0
"""

from __future__ import annotations

import sqlite3

import pytest

from llmgw.cache import CacheStore, cache_key
from llmgw.config import (
    CacheCfg,
    CooldownCfg,
    DeploymentCfg,
    GroupCfg,
    LLMGWConfig,
    ProviderCfg,
    RouterCfg,
    TaskCfg,
)
from llmgw.gateway import Gateway
from llmgw.models import ChatRequest, FailureInfo, Message, Usage
from llmgw.prompt_builder import (
    build_messages,
    check_prefix_pollution,
    rebuild_for_request,
)
from llmgw.providers.fake import FakeProvider
from llmgw.resilience import AllModelsFailed, FakeClock
from llmgw.store import Store


def _cfg(*, enabled: bool = True, ttl_s: int = 600) -> LLMGWConfig:
    return LLMGWConfig(
        providers={"fake": ProviderCfg(kind="fake")},
        groups={
            "cheap": GroupCfg(
                deployments=[
                    DeploymentCfg(
                        id="c", provider="fake", model="m", price={"input": 10.0, "output": 50.0}
                    )
                ]
            )
        },
        router=RouterCfg(),
        cooldown=CooldownCfg(),
        cache=CacheCfg(enabled=enabled, ttl_s=ttl_s),
        tasks={"_default": TaskCfg(policy="single", primary="cheap")},
    )


def _req(content: str = "hi", **kw) -> ChatRequest:
    return ChatRequest(task="_default", messages=[Message(role="user", content=content)], **kw)


# ---------------- 键 ----------------


def test_key_is_stable_and_order_sensitive_to_params() -> None:
    a = cache_key("t", "g", _req("hi"))
    b = cache_key("t", "g", _req("hi"))
    assert a == b


def test_key_changes_with_task_group_or_content() -> None:
    base = cache_key("t", "g", _req("hi"))
    assert cache_key("t2", "g", _req("hi")) != base
    assert cache_key("t", "g2", _req("hi")) != base
    assert cache_key("t", "g", _req("hello")) != base


def test_key_changes_with_generation_params() -> None:
    base = cache_key("t", "g", _req("hi"))
    assert cache_key("t", "g", _req("hi", temperature=0.7)) != base
    assert cache_key("t", "g", _req("hi", max_tokens=64)) != base
    assert cache_key("t", "g", _req("hi", response_format="json")) != base


def test_metadata_does_not_affect_key() -> None:
    """metadata 是业务标签，按规格不参与缓存键。"""
    a = cache_key("t", "g", _req("hi", metadata={"user": "1"}))
    b = cache_key("t", "g", _req("hi", metadata={"user": "2"}))
    assert a == b


# ---------------- 第二次调用命中且成本为 0 ----------------


def test_second_call_hits_cache_and_costs_zero(tmp_path) -> None:
    fake = FakeProvider(usage=Usage(input_tokens=100, output_tokens=10))
    gw = Gateway(
        _cfg(), providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock()
    )

    first = gw.chat(_req("同样的提示词"))
    second = gw.chat(_req("同样的提示词"))

    assert first.local_cache_hit is False
    assert first.cost_usd > 0
    assert second.local_cache_hit is True
    assert second.cost_usd == 0.0
    assert second.text == first.text
    assert fake.call_count == 1, "第二次不应再出网"
    assert second.attempts == [], "命中不产生 attempts 行"


def test_cache_hit_row_records_saved_usd(tmp_path) -> None:
    fake = FakeProvider(usage=Usage(input_tokens=100, output_tokens=10))
    gw = Gateway(
        _cfg(), providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock()
    )
    first = gw.chat(_req())
    gw.chat(_req())

    conn = sqlite3.connect(gw.store.db_path)
    try:
        rows = conn.execute(
            "SELECT local_cache_hit, cost_usd, saved_usd FROM calls ORDER BY id"
        ).fetchall()
    finally:
        conn.close()

    assert rows[0] == (0, pytest.approx(first.cost_usd), 0.0)
    assert rows[1][0] == 1
    assert rows[1][1] == 0.0
    assert rows[1][2] == pytest.approx(first.cost_usd)


def test_hit_rate_recomputable_from_db(tmp_path) -> None:
    """门 B：命中率能从数据库复算。"""
    fake = FakeProvider()
    gw = Gateway(
        _cfg(), providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock()
    )

    for _ in range(3):
        gw.chat(_req("同一句"))

    conn = sqlite3.connect(gw.store.db_path)
    try:
        total, hits = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(local_cache_hit), 0) FROM calls"
        ).fetchone()
    finally:
        conn.close()

    assert total == 3 and hits == 2
    assert hits / total == pytest.approx(2 / 3)


# ---------------- 开关与逐次覆盖 ----------------


def test_cache_disabled_always_calls_provider(tmp_path) -> None:
    fake = FakeProvider()
    gw = Gateway(
        _cfg(enabled=False),
        providers={"fake": fake},
        store=Store(tmp_path / "t.db"),
        clock=FakeClock(),
    )

    gw.chat(_req())
    gw.chat(_req())

    assert fake.call_count == 2


def test_request_can_bypass_cache(tmp_path) -> None:
    fake = FakeProvider()
    gw = Gateway(
        _cfg(), providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock()
    )
    gw.chat(_req())

    resp = gw.chat(_req(cache=False))

    assert resp.local_cache_hit is False
    assert fake.call_count == 2


def test_cache_does_not_hide_failures(tmp_path) -> None:
    """失败的结果不能进缓存，否则一次故障会被固化。"""
    cfg = _cfg()
    cfg.router.retry_policy = {"server": 0}  # 不重试，一次失败即放弃
    fake = FakeProvider()
    fake.script("c", outcomes=[FailureInfo(kind="server", status=500)])
    gw = Gateway(cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock())

    with pytest.raises(AllModelsFailed):
        gw.chat(_req())

    assert gw.cache is not None and gw.cache.stats()["entries"] == 0

    fake.script("c", outcomes=[])  # 恢复正常
    resp = gw.chat(_req())
    assert resp.local_cache_hit is False


def test_missing_price_results_are_not_cached(tmp_path) -> None:
    """计价不完整不能缓存，否则错误会一直延续。"""
    cfg = _cfg()
    cfg.groups["cheap"].deployments[0].price = {"input": 10.0, "output": 50.0}
    fake = FakeProvider(usage=Usage(input_tokens=10, output_tokens=10, cache_read_tokens=5))
    # cache_read 没配价 → missing_price
    gw = Gateway(cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock())

    first = gw.chat(_req())
    assert first.attempts[0].cost_status == "missing_price"
    assert gw.cache is not None and gw.cache.stats()["entries"] == 0


# ---------------- TTL ----------------


def test_expired_entry_is_a_miss(tmp_path) -> None:
    clock = FakeClock()
    store = CacheStore(tmp_path / "c.db", ttl_s=60, clock=clock)
    usage = Usage(input_tokens=1, output_tokens=1)
    store.put(
        "k",
        task="t",
        group="g",
        deployment_id="d",
        model="m",
        text="old",
        usage=usage,
        cost_usd=0.1,
        cost_status="ok",
    )

    assert store.get("k") is not None
    clock.advance(61)
    assert store.get("k") is None, "超过 ttl 应视为未命中"


# ---------------- prompt_builder ----------------


def test_fixed_prefix_comes_first() -> None:
    built = build_messages(
        fixed=[Message(role="system", content="你是助手")],
        user="今天天气",
    )
    assert [m.role for m in built.messages] == ["system", "user"]
    assert built.fixed_count == 1


def test_user_message_in_fixed_is_moved_to_suffix() -> None:
    built = build_messages(
        fixed=[Message(role="user", content="这条不该在前缀")],
        user="真正的问题",
    )
    assert built.fixed_count == 0
    assert built.messages[0].content == "这条不该在前缀"


def test_rebuild_moves_system_to_front() -> None:
    req = ChatRequest(
        task="t",
        messages=[
            Message(role="user", content="问题"),
            Message(role="system", content="规则"),
        ],
    )
    built = rebuild_for_request(req)
    assert built.messages[0].role == "system"
    assert built.fixed_count == 1
    assert built.messages[1].role == "user"


@pytest.mark.parametrize(
    "content",
    [
        "今天是 2026-12-11，请总结",
        "请求 ID 550e8400-e29b-41d4-a716-446655440000",
        "当前时间是 15:30",
        "trace 1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d",
    ],
)
def test_prefix_pollution_is_detected(content: str) -> None:
    """门 B：污染检测必须能被构造用例触发。"""
    warnings = check_prefix_pollution([Message(role="system", content=content)])
    assert warnings, f"应报污染: {content}"


def test_clean_system_prompt_has_no_warnings() -> None:
    warnings = check_prefix_pollution(
        [Message(role="system", content="你是一名严谨的简历评估助手，只输出 JSON。")]
    )
    assert warnings == []


def test_user_message_is_not_flagged() -> None:
    """user 内容天然可变，不能报警。"""
    warnings = check_prefix_pollution([Message(role="user", content="今天是 2026-12-11，帮我看看")])
    assert warnings == []


def test_build_messages_reports_pollution_in_fixed_part() -> None:
    built = build_messages(
        fixed=[Message(role="system", content="今天是 2026-12-11")],
        user="hi",
    )
    assert built.warnings
    assert built.warnings[0].index == 0
