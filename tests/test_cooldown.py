"""冷却测试（v2 §10.1：allowed_fails / 错误率 / 单部署保护 / 时长优先级 /
探测与升级 / 全冷却 / 跨进程）。"""

import subprocess
import sys

import pytest

from llmgw.config import CooldownCfg, ErrorRateCfg
from llmgw.models import FailureInfo
from llmgw.resilience import CooldownManager, FakeClock, RealClock
from llmgw.store import Store


def _mgr(build, tmp_path, *, groups=None, cooldown=None):
    groups = groups or {
        "cheap": [build.dep("cheap-a"), build.dep("cheap-b")],
    }
    cfg = build.cfg(groups, cooldown=cooldown)
    store = Store(tmp_path / "t.db")
    clock = FakeClock()
    return CooldownManager(cfg, store.db_path, clock), cfg, clock


def _high_allowed() -> CooldownCfg:
    return CooldownCfg(allowed_fails={"server": 1000, "timeout": 1000}, fail_window_s=60)


# ---- allowed_fails 按类型计数 ----

def test_auth_cools_on_first_failure(build, tmp_path) -> None:
    m, cfg, _ = _mgr(build, tmp_path)
    dep = cfg.groups["cheap"].deployments[0]
    m.record_failure(dep, FailureInfo(kind="auth", status=401), group_size=2)
    assert m.is_cooled(dep.id)


def test_timeout_cools_on_sixth_failure(build, tmp_path) -> None:
    m, cfg, _ = _mgr(build, tmp_path)
    dep = cfg.groups["cheap"].deployments[0]
    for i in range(5):
        m.record_failure(dep, FailureInfo(kind="timeout"), group_size=2)
        assert not m.is_cooled(dep.id), f"第 {i + 1} 次不应冷却"
    m.record_failure(dep, FailureInfo(kind="timeout"), group_size=2)
    assert m.is_cooled(dep.id), "第 6 次应冷却"


def test_fail_count_expires_after_window(build, tmp_path) -> None:
    m, cfg, clock = _mgr(build, tmp_path)
    dep = cfg.groups["cheap"].deployments[0]
    for _ in range(5):
        m.record_failure(dep, FailureInfo(kind="timeout"), group_size=2)
    clock.advance(61)  # 超过 fail_window_s
    m.record_failure(dep, FailureInfo(kind="timeout"), group_size=2)
    assert not m.is_cooled(dep.id), "旧计数应已过期，只剩 1 次"


# ---- 错误率规则 ----

def test_error_rate_triggers_at_threshold(build, tmp_path) -> None:
    cooldown = CooldownCfg(
        allowed_fails={"server": 1000},
        error_rate=ErrorRateCfg(window_s=60, min_calls=10, threshold=0.5),
    )
    m, cfg, _ = _mgr(build, tmp_path, cooldown=cooldown)
    dep = cfg.groups["cheap"].deployments[0]
    for _ in range(5):
        m.record_success(dep)
        m.record_failure(dep, FailureInfo(kind="server"), group_size=2)
    assert m.is_cooled(dep.id)


def test_error_rate_needs_min_calls(build, tmp_path) -> None:
    cooldown = CooldownCfg(
        allowed_fails={"server": 1000},
        error_rate=ErrorRateCfg(window_s=60, min_calls=10, threshold=0.5),
    )
    m, cfg, _ = _mgr(build, tmp_path, cooldown=cooldown)
    dep = cfg.groups["cheap"].deployments[0]
    for _ in range(4):
        m.record_success(dep)
        m.record_failure(dep, FailureInfo(kind="server"), group_size=2)
    m.record_failure(dep, FailureInfo(kind="server"), group_size=2)  # 第 9 次
    assert not m.is_cooled(dep.id), "调用数不足 min_calls，不应冷却"


def test_lone_deployment_is_protected_from_error_rate(build, tmp_path) -> None:
    cooldown = CooldownCfg(
        allowed_fails={"server": 1000},
        error_rate=ErrorRateCfg(window_s=60, min_calls=10, threshold=0.5),
    )
    m, cfg, _ = _mgr(
        build, tmp_path, groups={"cheap": [build.dep("cheap-a")]}, cooldown=cooldown
    )
    dep = cfg.groups["cheap"].deployments[0]
    for _ in range(5):
        m.record_success(dep)
        m.record_failure(dep, FailureInfo(kind="server"), group_size=1)
    assert not m.is_cooled(dep.id), "单部署组不受错误率规则冷却"


def test_lone_deployment_auth_still_cools(build, tmp_path) -> None:
    m, cfg, _ = _mgr(build, tmp_path, groups={"cheap": [build.dep("cheap-a")]})
    dep = cfg.groups["cheap"].deployments[0]
    m.record_failure(dep, FailureInfo(kind="auth", status=401), group_size=1)
    assert m.is_cooled(dep.id), "auth（allowed_fails=0）不受单部署保护"


# ---- 不计数 ----

@pytest.mark.parametrize(
    "kind", ["bad_request", "not_found", "context_window", "content_policy"]
)
def test_non_counting_failures_never_cool(build, tmp_path, kind: str) -> None:
    m, cfg, _ = _mgr(build, tmp_path)
    dep = cfg.groups["cheap"].deployments[0]
    for _ in range(10):
        m.record_failure(dep, FailureInfo(kind=kind), group_size=2)
    assert not m.is_cooled(dep.id)


# ---- 冷却时长优先级 ----

@pytest.mark.parametrize(
    ("cooldown_s", "retry_after", "expected"),
    [
        (7.0, None, 7.0),        # 部署自配
        (None, 42.0, 42.0),      # Retry-After
        (None, 1000.0, 60.0),    # Retry-After 超上限被截断
        (None, None, 5.0),       # 默认
    ],
)
def test_duration_priority(build, tmp_path, cooldown_s, retry_after, expected) -> None:
    m, cfg, clock = _mgr(
        build,
        tmp_path,
        groups={"cheap": [build.dep("cheap-a", cooldown_s=cooldown_s)]},
    )
    dep = cfg.groups["cheap"].deployments[0]
    m.record_failure(
        dep, FailureInfo(kind="auth", status=401, retry_after_s=retry_after), group_size=2
    )
    st = m._state(dep.id)
    assert st is not None
    assert st[1] - clock.wall() == pytest.approx(expected)


# ---- 探测与升级 ----

def test_probe_allows_only_one_and_escalates(build, tmp_path) -> None:
    m, cfg, clock = _mgr(build, tmp_path, groups={"cheap": [build.dep("cheap-a")]})
    dep = cfg.groups["cheap"].deployments[0]

    m.record_failure(dep, FailureInfo(kind="auth", status=401), group_size=1)
    st = m._state(dep.id)
    assert st[0] == "cooling" and st[2] == 0
    assert st[1] - clock.wall() == pytest.approx(5.0)

    clock.advance(5)
    assert not m.is_cooled(dep.id)
    assert m.select([dep], exclude=set()) is dep     # 放行 1 个探测
    assert m.select([dep], exclude=set()) is None    # 第二个探测被挡住

    m.record_failure(dep, FailureInfo(kind="server"), group_size=1)  # 探测失败
    st = m._state(dep.id)
    assert st[2] == 1
    assert st[1] - clock.wall() == pytest.approx(10.0)  # 5 × 2

    clock.advance(10)
    assert m.select([dep], exclude=set()) is dep
    m.record_failure(dep, FailureInfo(kind="server"), group_size=1)
    st = m._state(dep.id)
    assert st[2] == 2
    assert st[1] - clock.wall() == pytest.approx(20.0)  # 5 × 2²

    clock.advance(20)
    assert m.select([dep], exclude=set()) is dep
    m.record_success(dep)                              # 探测成功 → 恢复
    assert m._state(dep.id) is None
    assert m.select([dep], exclude=set()) is dep


def test_escalation_is_capped(build, tmp_path) -> None:
    m, cfg, clock = _mgr(
        build, tmp_path, groups={"cheap": [build.dep("cheap-a", cooldown_s=200.0)]}
    )
    dep = cfg.groups["cheap"].deployments[0]
    m.record_failure(dep, FailureInfo(kind="auth", status=401), group_size=1)
    assert m._state(dep.id)[1] - clock.wall() == pytest.approx(200.0)
    clock.advance(200)
    m.select([dep], exclude=set())
    m.record_failure(dep, FailureInfo(kind="server"), group_size=1)
    st = m._state(dep.id)
    assert st[2] == 1
    assert st[1] - clock.wall() == pytest.approx(300.0)  # 400 封顶 300


# ---- 全冷却 / pick_anyway ----

def test_all_cooled(build, tmp_path) -> None:
    m, cfg, _ = _mgr(build, tmp_path)
    deps = cfg.groups["cheap"].deployments
    m.force_cool_all("cheap", until_s=60)
    assert m.select(deps, exclude=set()) is None
    assert m.soonest_recovery("cheap") == pytest.approx(60.0)


def test_pick_anyway_when_all_cooled(build, tmp_path) -> None:
    cooldown = CooldownCfg(pick_anyway_when_all_cooled=True)
    m, cfg, _ = _mgr(build, tmp_path, cooldown=cooldown)
    deps = cfg.groups["cheap"].deployments
    m.force_cool_all("cheap", until_s=60)
    assert m.select(deps, exclude=set()) is not None


# ---- 跨进程共享 ----

def test_cooldown_visible_across_processes(build, tmp_path) -> None:
    # 用真实时钟：另一个进程用 RealClock 读同一张表，时间基准必须一致
    cfg = build.cfg({"cheap": [build.dep("cheap-a")]})
    store = Store(tmp_path / "t.db")
    m = CooldownManager(cfg, store.db_path, RealClock())
    m.force_cool_all("cheap", until_s=3600)
    db_path = str(m.db_path)

    script = "\n".join(
        [
            "import sys",
            "from llmgw.config import DeploymentCfg, GroupCfg, LLMGWConfig",
            "from llmgw.resilience import CooldownManager, RealClock",
            "cfg = LLMGWConfig(groups={'cheap': GroupCfg(deployments=["
            "DeploymentCfg(id='cheap-a', provider='fake', model='m')])})",
            "m = CooldownManager(cfg, sys.argv[1], RealClock())",
            "print('EXCLUDED' if m.select(cfg.groups['cheap'].deployments, set())"
            " is None else 'VISIBLE')",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", script, db_path],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "EXCLUDED" in result.stdout, result.stderr
