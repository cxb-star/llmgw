"""配置旋钮是否真的接到代码上（防"假开关"）。

每一项都对应过去"配置里写了、代码从不读"的字段：
cache.enabled / connect_timeout_s / task.timeout_s / task.fallbacks / provider_cost。
"""

from __future__ import annotations

import httpx
import pytest

from llmgw import config as C
from llmgw.config import (
    CooldownCfg,
    DeploymentCfg,
    GroupCfg,
    LLMGWConfig,
    ProviderCfg,
    RouterCfg,
    TaskCfg,
    load_config,
)
from llmgw.gateway import Gateway
from llmgw.models import ChatRequest, FailureInfo, Message, Usage
from llmgw.pricing import compute_cost
from llmgw.providers.base import build_timeout
from llmgw.providers.fake import FakeProvider
from llmgw.providers.openai_compat import OpenAICompatProvider
from llmgw.resilience import FakeClock
from llmgw.store import Store

# ---------------- cache.enabled 必须被拒绝，不能静默为真 ----------------


def test_cache_enabled_true_is_rejected() -> None:
    errors = C.validate_dict({"cache": {"enabled": True}, "groups": {}, "providers": {}})
    assert any("cache.enabled" in e for e in errors), errors


def test_cache_enabled_false_is_accepted() -> None:
    errors = C.validate_dict({"cache": {"enabled": False}, "groups": {}, "providers": {}})
    assert not errors, errors


# ---------------- connect_timeout_s 必须短于 timeout_s ----------------


def test_connect_timeout_must_be_shorter_than_total() -> None:
    errors = C.validate_dict({"router": {"timeout_s": 5, "connect_timeout_s": 5, "deadline_s": 60}})
    assert any("connect_timeout_s" in e for e in errors), errors


def test_connect_timeout_must_be_positive() -> None:
    errors = C.validate_dict({"router": {"timeout_s": 5, "connect_timeout_s": 0, "deadline_s": 60}})
    assert any("connect_timeout_s" in e for e in errors), errors


def test_build_timeout_splits_connect_and_total() -> None:
    t = build_timeout(30.0, 3.0)
    assert t.connect == 3.0
    assert t.read == 30.0


def test_build_timeout_degrades_to_single_value() -> None:
    """连接超时缺失/不合法时退回单一总超时，不抛异常。"""
    assert build_timeout(10.0, None).connect == 10.0
    assert build_timeout(10.0, 0).connect == 10.0
    assert build_timeout(10.0, 99).connect == 10.0


def test_provider_passes_connect_timeout_to_httpx() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["timeout"] = request.extensions.get("timeout")
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                "model": "m",
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatProvider(base_url="https://x.invalid/v1", client=client)
    dep = DeploymentCfg(id="d", provider="p", model="m")
    req = ChatRequest(task="t", messages=[Message(role="user", content="hi")])

    provider.call(dep, req, timeout_s=20, connect_timeout_s=2)

    assert captured["timeout"]["connect"] == 2
    assert captured["timeout"]["read"] == 20


# ---------------- task.timeout_s 必须覆盖 router.timeout_s ----------------


def _cfg_with_task(task: TaskCfg, router: RouterCfg | None = None) -> LLMGWConfig:
    return LLMGWConfig(
        providers={"fake": ProviderCfg(kind="fake")},
        groups={
            "cheap": GroupCfg(
                deployments=[
                    DeploymentCfg(
                        id="c", provider="fake", model="m", price={"input": 1, "output": 2}
                    )
                ]
            )
        },
        router=router or RouterCfg(),
        cooldown=CooldownCfg(),
        tasks={"_default": TaskCfg(policy="single", primary="cheap"), "slow": task},
    )


def test_task_timeout_resolution() -> None:
    cfg = _cfg_with_task(TaskCfg(policy="single", primary="cheap", timeout_s=7))
    assert cfg.task_timeout_s("slow") == 7.0
    assert cfg.task_timeout_s("_default") == cfg.router.timeout_s


def test_task_timeout_overrides_at_call_site(tmp_path) -> None:
    """chat() 必须把任务级超时交给 runner，而不是永远用 router.timeout_s。"""
    cfg = _cfg_with_task(TaskCfg(policy="single", primary="cheap", timeout_s=7))
    seen: list[float] = []

    fake = FakeProvider()
    original = fake.call

    def spy(dep, req, timeout_s, connect_timeout_s=None):
        seen.append(timeout_s)
        return original(dep, req, timeout_s, connect_timeout_s)

    fake.call = spy  # type: ignore[method-assign]
    gw = Gateway(cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock())

    gw.chat(ChatRequest(task="slow", messages=[Message(role="user", content="hi")]))

    assert seen == [7.0]


def test_task_timeout_must_be_below_deadline() -> None:
    errors = C.validate_dict(
        {
            "router": {"timeout_s": 10, "deadline_s": 30},
            "tasks": {"_default": {"policy": "single", "timeout_s": 30}},
        }
    )
    assert any("timeout_s" in e and "deadline_s" in e for e in errors), errors


# ---------------- task.fallbacks 必须参与路由 ----------------


def test_task_fallbacks_are_first_in_lookup_order() -> None:
    cfg = _cfg_with_task(TaskCfg(policy="single", primary="cheap", fallbacks=["task_backup"]))
    cfg.groups["task_backup"] = GroupCfg(
        deployments=[
            DeploymentCfg(id="tb", provider="fake", model="m", price={"input": 1, "output": 2})
        ]
    )
    cfg.groups["router_backup"] = GroupCfg(
        deployments=[
            DeploymentCfg(id="rb", provider="fake", model="m", price={"input": 1, "output": 2})
        ]
    )
    cfg.router.fallbacks = {"cheap": [C.FallbackTarget(group="router_backup")]}

    targets = [t.group for t in cfg.fallback_targets("cheap", task="slow")]
    assert targets[:2] == ["task_backup", "router_backup"], targets


def test_task_fallbacks_are_used_when_group_fails(tmp_path) -> None:
    cfg = _cfg_with_task(TaskCfg(policy="single", primary="cheap", fallbacks=["rescuer"]))
    cfg.groups["rescuer"] = GroupCfg(
        deployments=[
            DeploymentCfg(id="r1", provider="fake", model="m2", price={"input": 1, "output": 2})
        ]
    )
    cfg.router.retry_policy = {"server": 0}
    cfg.router.max_fallbacks = 2  # 默认 0 表示"不许 fallback"

    fake = FakeProvider()
    fake.script("c", outcomes=[FailureInfo(kind="server", status=500)] * 3)
    gw = Gateway(cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock())

    resp = gw.chat(ChatRequest(task="slow", messages=[Message(role="user", content="hi")]))

    assert resp.final_group == "rescuer"
    assert resp.fallback_depth == 1


def test_task_fallbacks_deduplicate_against_router() -> None:
    cfg = _cfg_with_task(TaskCfg(policy="single", primary="cheap", fallbacks=["backup"]))
    cfg.groups["backup"] = GroupCfg(
        deployments=[
            DeploymentCfg(id="b", provider="fake", model="m", price={"input": 1, "output": 2})
        ]
    )
    cfg.router.fallbacks = {"cheap": [C.FallbackTarget(group="backup")]}

    targets = [t.group for t in cfg.fallback_targets("cheap", task="slow")]
    assert targets.count("backup") == 1, targets


# ---------------- provider_reported 必须能被产生 ----------------


def test_compute_cost_prefers_provider_cost() -> None:
    usage = Usage(input_tokens=100, output_tokens=10)
    price = {"input": 1e-6, "output": 1e-6, "cache_read": None, "cache_write": None, "free": False}

    cost, status = compute_cost(usage, price, provider_cost=0.123)

    assert cost == pytest.approx(0.123)
    assert status == "provider_reported"


def test_provider_cost_none_falls_back_to_price_table() -> None:
    usage = Usage(input_tokens=1_000_000, output_tokens=0)
    price = {"input": 2e-6, "output": 1e-6, "cache_read": None, "cache_write": None, "free": False}

    cost, status = compute_cost(usage, price, provider_cost=None)

    assert cost == pytest.approx(2.0)
    assert status == "ok"


def test_openai_adapter_reads_cost_field() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1, "cost": 0.00042},
                "model": "m",
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatProvider(base_url="https://x.invalid/v1", client=client)
    dep = DeploymentCfg(id="d", provider="p", model="m")
    req = ChatRequest(task="t", messages=[Message(role="user", content="hi")])

    r = provider.call(dep, req, timeout_s=10)

    assert r.provider_cost == pytest.approx(0.00042)


def test_openai_adapter_without_cost_leaves_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1},
                "model": "m",
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatProvider(base_url="https://x.invalid/v1", client=client)
    dep = DeploymentCfg(id="d", provider="p", model="m")
    req = ChatRequest(task="t", messages=[Message(role="user", content="hi")])

    assert provider.call(dep, req, timeout_s=10).provider_cost is None


def test_gateway_records_provider_reported_status(tmp_path) -> None:
    cfg = _cfg_with_task(TaskCfg(policy="single", primary="cheap"))
    fake = FakeProvider()

    from llmgw.providers.base import ProviderResult

    def fake_call(dep, req, timeout_s, connect_timeout_s=None):
        return ProviderResult(
            text="x",
            usage=Usage(input_tokens=1, output_tokens=1),
            model="m",
            provider_cost=0.5,
        )

    fake.call = fake_call  # type: ignore[method-assign]
    gw = Gateway(cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock())

    resp = gw.chat(ChatRequest(task="_default", messages=[Message(role="user", content="hi")]))

    assert resp.cost_usd == pytest.approx(0.5)
    assert resp.attempts[0].cost_status == "provider_reported"


# ---------------- 示例配置必须自洽 ----------------


def test_example_yaml_passes_loading(tmp_path) -> None:
    """示例配置改过 cache.enabled 后仍要完整加载（不只是 validate_dict）。"""
    from pathlib import Path

    cfg = load_config(Path(__file__).parent.parent / "llmgw.example.yaml")
    assert cfg.cache.enabled is False
