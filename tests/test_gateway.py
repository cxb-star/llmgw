"""Gateway 最小流程测试（T1.4：single 策略、无缓存、无重试）。"""

import sqlite3

import pytest

from llmgw.config import (
    DeploymentCfg,
    GroupCfg,
    LLMGWConfig,
    ProviderCfg,
    RouterCfg,
    TaskCfg,
)
from llmgw.gateway import Gateway
from llmgw.models import ChatRequest, FailureInfo, Message, Usage
from llmgw.providers.fake import FakeProvider
from llmgw.resilience import AllModelsFailed, FakeClock
from llmgw.store import Store


def _cfg(router: RouterCfg | None = None) -> LLMGWConfig:
    return LLMGWConfig(
        providers={"fake": ProviderCfg(kind="fake")},
        groups={
            "cheap": GroupCfg(
                deployments=[
                    DeploymentCfg(
                        id="cheap-a", provider="fake", model="m1",
                        price={"input": 10.0, "output": 50.0},
                    )
                ]
            ),
            "strong": GroupCfg(
                deployments=[
                    DeploymentCfg(
                        id="strong-a", provider="fake", model="m2",
                        price={"input": 3.0, "output": 15.0},
                    )
                ]
            ),
        },
        router=router or RouterCfg(),
        tasks={"_default": TaskCfg(policy="single", primary="cheap")},
    )


def _req() -> ChatRequest:
    return ChatRequest(task="_default", messages=[Message(role="user", content="hi")])


def _query(store: Store, sql: str) -> list:
    conn = sqlite3.connect(str(store.db_path))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_single_success_persists_and_costs(tmp_path) -> None:
    fake = FakeProvider(text="你好", usage=Usage(input_tokens=100, output_tokens=10))
    gw = Gateway(_cfg(), providers={"fake": fake}, store=Store(tmp_path / "t.db"))

    resp = gw.chat(_req())

    # 成本非零且与手算一致：100*10/1e6 + 10*50/1e6 = 0.0015
    assert resp.cost_usd == pytest.approx(0.0015)
    assert resp.final_group == "cheap"
    assert resp.final_deployment_id == "cheap-a"
    assert resp.fallback_used is False

    calls = _query(gw.store, "SELECT * FROM calls")
    attempts = _query(gw.store, "SELECT * FROM attempts")
    assert len(calls) == 1
    assert len(attempts) == 1
    assert calls[0]["ok"] == 1
    assert calls[0]["cost_usd"] == pytest.approx(0.0015)
    assert calls[0]["final_group"] == "cheap"
    assert attempts[0]["call_id"] == calls[0]["id"]
    assert attempts[0]["ok"] == 1
    assert attempts[0]["input_tokens"] == 100
    assert attempts[0]["output_tokens"] == 10


def test_failure_persists_and_raises(tmp_path) -> None:
    fake = FakeProvider()
    fake.script("cheap-a", outcomes=[FailureInfo(kind="server", status=500)] * 3)
    cfg = _cfg(RouterCfg(retry_policy={"server": 0}))  # 不重试，一次就放弃
    gw = Gateway(
        cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock()
    )

    with pytest.raises(AllModelsFailed) as ei:
        gw.chat(_req())

    assert ei.value.attempts[0].failure.kind == "server"

    calls = _query(gw.store, "SELECT * FROM calls")
    attempts = _query(gw.store, "SELECT * FROM attempts")
    assert len(calls) == 1 and len(attempts) == 1
    assert calls[0]["ok"] == 0
    assert calls[0]["error_kind"] == "server"
    assert calls[0]["cost_usd"] == 0.0
    assert attempts[0]["ok"] == 0
    assert attempts[0]["status_code"] == 500


def test_missing_provider_is_config_error(tmp_path) -> None:
    # 未注册 provider "fake"
    gw = Gateway(_cfg(), providers={}, store=Store(tmp_path / "t.db"))
    with pytest.raises(Exception) as ei:
        gw.chat(_req())
    # ConfigError 是 ValueError 子类，且不应落库
    assert "未注册" in str(ei.value)
    assert _query(gw.store, "SELECT * FROM calls") == []
