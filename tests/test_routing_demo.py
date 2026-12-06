"""探针 fake_routing_demo.py 的三组断言（v2 §10.1 A/B/C）。"""

import pytest

from llmgw.config import RouterCfg
from llmgw.gateway import Gateway
from llmgw.models import ChatRequest, FailureInfo, Message
from llmgw.providers.fake import FakeProvider
from llmgw.resilience import AllCooledDown, FakeClock
from llmgw.store import Store


def _req() -> ChatRequest:
    return ChatRequest(task="_default", messages=[Message(role="user", content="hi")])


def test_A_retry_moves_to_other_deployment(build, tmp_path) -> None:
    cfg = build.cfg(
        {"cheap": [build.dep("cheap-a", weight=1), build.dep("cheap-b", weight=0)]}
    )
    fake = FakeProvider()
    fake.script("cheap-a", first=FailureInfo(kind="server", status=500))
    fake.script("cheap-b", first=None)
    gw = Gateway(
        cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock()
    )

    resp = gw.chat(_req())

    assert resp.final_deployment_id == "cheap-b"
    assert len(resp.attempts) == 2, "应记录 2 次尝试（失败+成功）"
    assert fake.call_count == 2, "SDK 重试必须为 0：底层调用次数 == len(attempts)"


def test_B_context_window_goes_to_long_group(build, tmp_path) -> None:
    cfg = build.cfg(
        {
            "cheap": [build.dep("cheap-a", weight=1), build.dep("cheap-b", weight=0)],
            "cheap_long": [build.dep("cheap-long-a")],
        },
        router=RouterCfg(
            context_window_fallbacks={"cheap": build.fb("cheap_long")},
            max_fallbacks=3,
        ),
    )
    fake = FakeProvider()
    fake.script("cheap-a", first=FailureInfo(kind="context_window", status=400))
    gw = Gateway(
        cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock()
    )

    resp = gw.chat(_req())

    assert resp.final_group == "cheap_long", "直接跳长上下文组，不重试"
    assert resp.fallback_depth == 1


def test_C_all_cooled_raises_with_retry_after(build, tmp_path) -> None:
    cfg = build.cfg({"cheap": [build.dep("cheap-a")]})
    fake = FakeProvider()
    fake.script(
        "cheap-a",
        first=FailureInfo(kind="rate_limit", status=429, retry_after_s=30),
    )
    gw = Gateway(
        cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock()
    )
    gw.cooldowns.force_cool_all("cheap", until_s=60)

    with pytest.raises(AllCooledDown) as ei:
        gw.chat(_req())

    assert ei.value.retry_after_s > 0, f"retry_after_s 应 > 0，实际 {ei.value.retry_after_s}"
    assert fake.call_count == 0, "全冷却时不应发请求"
