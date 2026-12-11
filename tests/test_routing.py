"""阶段 C：gate / cascade 策略（plan.md 门 C）。

门 C 验收：
- 三种策略各有端到端测试
- gate 的便宜判定与升级路径可被断言
- cascade 的升级路径可被断言
- 同一任务切换策略只需改配置
"""

from __future__ import annotations

import sqlite3

import pytest

from llmgw.config import (
    CooldownCfg,
    DeploymentCfg,
    GroupCfg,
    LLMGWConfig,
    ProviderCfg,
    RouterCfg,
    TaskCfg,
)
from llmgw.gateway import Gateway
from llmgw.models import ChatRequest, Message
from llmgw.providers.base import ProviderResult
from llmgw.resilience import FakeClock
from llmgw.routing import parse_gate_verdict, plan_for, validate_output
from llmgw.store import Store


def _dep(dep_id: str, model: str = "m") -> DeploymentCfg:
    return DeploymentCfg(
        id=dep_id, provider="fake", model=model, price={"input": 10.0, "output": 50.0}
    )


def _cfg(task: TaskCfg, *, name: str = "t") -> LLMGWConfig:
    return LLMGWConfig(
        providers={"fake": ProviderCfg(kind="fake")},
        groups={
            "cheap": GroupCfg(deployments=[_dep("cheap-a", "cheap-m")]),
            "strong": GroupCfg(deployments=[_dep("strong-a", "strong-m")]),
        },
        router=RouterCfg(max_fallbacks=3),
        cooldown=CooldownCfg(),
        tasks={"_default": TaskCfg(policy="single", primary="cheap"), name: task},
    )


class ScriptedFake:
    """按 (group, 调用序) 返回脚本化结果，用来断言"谁被调了几次"。"""

    kind = "fake"

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, str]] = []  # (deployment_id, 最后一条 user 内容)

    def call(self, dep, req, timeout_s, connect_timeout_s=None):
        text = req.messages[-1].content
        self.calls.append((dep.id, text))
        out = self.handler(dep.id, text, len(self.calls))
        if isinstance(out, str):
            return ProviderResult(
                text=out,
                usage=__import__("llmgw.models", fromlist=["Usage"]).Usage(
                    input_tokens=10, output_tokens=5
                ),
                model=dep.model,
            )
        raise out

    @property
    def groups_called(self) -> list[str]:
        return [d for d, _ in self.calls]


def _req(task: str, content: str = "帮我做点什么") -> ChatRequest:
    return ChatRequest(task=task, messages=[Message(role="user", content=content)])


# ---------------- 单元：判定解析与校验器 ----------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("easy", False),
        ("hard", True),
        ("Easy.", False),
        ("  HARD  ", True),
        ("简单", False),
        ("困难", True),
        ("我认为这是 hard，因为需要推理", True),
        ("", True),  # 判不出来 → 保守当作难
        ("???", True),
    ],
)
def test_parse_gate_verdict(text: str, expected: bool) -> None:
    assert parse_gate_verdict(text) is expected


def test_json_validator_accepts_plain_json() -> None:
    assert validate_output("json_valid", '{"a": 1}').ok


def test_json_validator_accepts_fenced_json() -> None:
    assert validate_output("json_valid", '```json\n{"a": 1}\n```').ok


def test_json_validator_rejects_text() -> None:
    v = validate_output("json_valid", "这不是 JSON")
    assert not v.ok
    assert "JSON" in v.reason


def test_json_validator_rejects_empty() -> None:
    assert not validate_output("json_valid", "").ok


def test_unknown_validator_is_config_error() -> None:
    from llmgw.config import ConfigError

    with pytest.raises(ConfigError):
        validate_output("nope", "{}")


def test_no_validator_accepts_anything() -> None:
    assert validate_output(None, "随便").ok


# ---------------- 计划解析 ----------------


def test_plan_single() -> None:
    p = plan_for("x", TaskCfg(policy="single", primary="cheap"))
    assert p.start_group == "cheap" and p.upgrade_group is None


def test_plan_gate() -> None:
    p = plan_for(
        "x",
        TaskCfg(policy="gate", gate_model="cheap", easy_model="cheap", hard_model="strong"),
    )
    assert (p.gate_group, p.start_group, p.upgrade_group) == ("cheap", "cheap", "strong")


def test_plan_cascade() -> None:
    p = plan_for(
        "x", TaskCfg(policy="cascade", first="cheap", escalate_to="strong", validator="json_valid")
    )
    assert (p.start_group, p.upgrade_group, p.validator) == ("cheap", "strong", "json_valid")


def test_plan_missing_fields_are_config_errors() -> None:
    from llmgw.config import ConfigError

    with pytest.raises(ConfigError) as ei:
        plan_for("x", TaskCfg(policy="gate", gate_model="cheap"))
    assert "easy_model" in str(ei.value)


# ---------------- gate 端到端 ----------------


def test_gate_easy_stays_on_cheap_group(tmp_path) -> None:
    cfg = _cfg(
        TaskCfg(policy="gate", gate_model="cheap", easy_model="cheap", hard_model="strong"),
        name="_default",
    )
    fake = ScriptedFake(lambda dep, text, n: "easy" if n == 1 else "答案")
    gw = Gateway(cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock())

    resp = gw.chat(_req("_default", "1+1"))

    assert resp.final_group == "cheap"
    assert fake.groups_called == ["cheap-a", "cheap-a"], "判定一次 + 正式一次"
    assert resp.route_reason == "gate:easy->cheap"


def test_gate_hard_escalates_to_strong(tmp_path) -> None:
    cfg = _cfg(
        TaskCfg(policy="gate", gate_model="cheap", easy_model="cheap", hard_model="strong"),
        name="_default",
    )
    fake = ScriptedFake(lambda dep, text, n: "hard" if n == 1 else "答案")
    gw = Gateway(cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock())

    resp = gw.chat(_req("_default", "推导一下这个证明"))

    assert resp.final_group == "strong"
    assert fake.groups_called == ["cheap-a", "strong-a"]
    assert resp.route_reason == "gate:hard->strong"


def test_gate_decision_is_recorded_with_its_own_cost(tmp_path) -> None:
    """门 C：gate 自身的 token 与成本要能单独看见。"""
    cfg = _cfg(
        TaskCfg(policy="gate", gate_model="cheap", easy_model="cheap", hard_model="strong"),
        name="_default",
    )
    fake = ScriptedFake(lambda dep, text, n: "hard" if n == 1 else "答案")
    gw = Gateway(cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock())
    gw.chat(_req("_default"))

    conn = sqlite3.connect(gw.store.db_path)
    try:
        rows = conn.execute("SELECT stage, grp, cost_usd FROM attempts ORDER BY id").fetchall()
        kinds = [r[0] for r in conn.execute("SELECT kind FROM routing_events").fetchall()]
    finally:
        conn.close()

    assert [r[0] for r in rows] == ["gate", "main"]
    assert rows[0][2] > 0, "判定本身要计费"
    assert "gate_verdict" in kinds


def test_gate_prompt_only_sends_a_snippet(tmp_path) -> None:
    """判定只截前 gate_chars 个字符，避免判定比正式调用还贵。"""
    cfg = _cfg(
        TaskCfg(
            policy="gate",
            gate_model="cheap",
            easy_model="cheap",
            hard_model="strong",
            gate_chars=20,
        ),
        name="_default",
    )
    seen: list[str] = []

    def handler(dep, text, n):
        seen.append(text)
        return "easy" if n == 1 else "答案"

    fake = ScriptedFake(handler)
    gw = Gateway(cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock())
    gw.chat(_req("_default", "x" * 100))

    assert len(seen[0]) == 20
    assert len(seen[1]) == 100


def test_gate_failure_is_conservative(tmp_path) -> None:
    """判定失败时当作难题，宁可多花钱。"""
    from llmgw.models import FailureInfo
    from llmgw.providers.base import ProviderError

    cfg = _cfg(
        TaskCfg(policy="gate", gate_model="cheap", easy_model="cheap", hard_model="strong"),
        name="_default",
    )
    cfg.router.retry_policy = {"server": 0}

    def handler(dep, text, n):
        if n == 1:
            raise ProviderError(FailureInfo(kind="server", status=500))
        return "答案"

    fake = ScriptedFake(handler)
    gw = Gateway(cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock())

    resp = gw.chat(_req("_default"))

    assert resp.final_group == "strong"


# ---------------- cascade 端到端 ----------------


def test_cascade_passes_on_first_answer(tmp_path) -> None:
    cfg = _cfg(
        TaskCfg(policy="cascade", first="cheap", escalate_to="strong", validator="json_valid"),
        name="_default",
    )
    fake = ScriptedFake(lambda dep, text, n: '{"ok": true}')
    gw = Gateway(cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock())

    resp = gw.chat(_req("_default"))

    assert resp.final_group == "cheap"
    assert fake.groups_called == ["cheap-a"], "校验通过不升级"
    assert resp.route_reason == "cascade:cheap"


def test_cascade_escalates_when_validation_fails(tmp_path) -> None:
    cfg = _cfg(
        TaskCfg(policy="cascade", first="cheap", escalate_to="strong", validator="json_valid"),
        name="_default",
    )
    fake = ScriptedFake(lambda dep, text, n: "不是 JSON" if n == 1 else '{"ok": true}')
    gw = Gateway(cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock())

    resp = gw.chat(_req("_default"))

    assert resp.final_group == "strong"
    assert fake.groups_called == ["cheap-a", "strong-a"]
    assert resp.route_reason == "cascade:cheap->strong"


def test_cascade_records_escalation_reason(tmp_path) -> None:
    cfg = _cfg(
        TaskCfg(policy="cascade", first="cheap", escalate_to="strong", validator="json_valid"),
        name="_default",
    )
    fake = ScriptedFake(lambda dep, text, n: "不是 JSON" if n == 1 else '{"ok": true}')
    gw = Gateway(cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock())
    gw.chat(_req("_default"))

    conn = sqlite3.connect(gw.store.db_path)
    try:
        rows = conn.execute(
            "SELECT kind, src, dst, detail_json FROM routing_events WHERE kind = 'cascade_escalate'"
        ).fetchall()
    finally:
        conn.close()

    assert len(rows) == 1
    assert rows[0][1] == "cheap" and rows[0][2] == "strong"
    assert "JSON" in rows[0][3]


def test_cascade_does_not_revalidate_upgraded_answer(tmp_path) -> None:
    """升级后不再校验，否则会一直循环。"""
    cfg = _cfg(
        TaskCfg(policy="cascade", first="cheap", escalate_to="strong", validator="json_valid"),
        name="_default",
    )
    fake = ScriptedFake(lambda dep, text, n: "始终不是 JSON")
    gw = Gateway(cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock())

    gw.chat(_req("_default"))

    assert len(fake.calls) == 2, "只调用两次（首答 + 升级），不会无限重试"


def test_cascade_without_escalation_target_returns_first_answer(tmp_path) -> None:
    cfg = _cfg(
        TaskCfg(policy="cascade", first="cheap", escalate_to="cheap", validator="json_valid"),
        name="_default",
    )
    fake = ScriptedFake(lambda dep, text, n: "不是 JSON")
    gw = Gateway(cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock())

    resp = gw.chat(_req("_default"))

    assert resp.final_group == "cheap"
    assert len(fake.calls) == 1


# ---------------- 换策略只改配置 ----------------


def test_switching_policy_is_config_only(tmp_path) -> None:
    """同一个任务名，只改 TaskCfg，业务调用方一个字都不用改。"""
    req = _req("jd")

    single_cfg = _cfg(TaskCfg(policy="single", primary="cheap"), name="jd")
    f1 = ScriptedFake(lambda dep, text, n: "答案")
    g1 = Gateway(
        single_cfg, providers={"fake": f1}, store=Store(tmp_path / "a.db"), clock=FakeClock()
    )
    r1 = g1.chat(req)

    cascade_cfg = _cfg(
        TaskCfg(policy="cascade", first="cheap", escalate_to="strong", validator="json_valid"),
        name="jd",
    )
    f2 = ScriptedFake(lambda dep, text, n: '{"ok": true}')
    g2 = Gateway(
        cascade_cfg, providers={"fake": f2}, store=Store(tmp_path / "b.db"), clock=FakeClock()
    )
    r2 = g2.chat(req)

    assert r1.route_reason == "single:cheap"
    assert r2.route_reason == "cascade:cheap"
    assert r1.text == "答案" and r2.text == '{"ok": true}'


def test_unknown_policy_is_rejected_before_any_call(tmp_path) -> None:
    from llmgw.config import ConfigError

    cfg = _cfg(TaskCfg(policy="magic", primary="cheap"), name="_default")
    fake = ScriptedFake(lambda dep, text, n: "x")
    gw = Gateway(cfg, providers={"fake": fake}, store=Store(tmp_path / "t.db"), clock=FakeClock())

    with pytest.raises(ConfigError):
        gw.chat(_req("_default"))
    assert fake.calls == [], "配置错误不应发请求"
