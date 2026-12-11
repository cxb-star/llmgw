"""弹性：时钟、重试决策、冷却、运行器（v2 §3 / §4 / §5）。

三大故障工具的作用范围（v2 §2.2）：
- 重试 retry：同一个组，再选一次（可能换部署）。
- fallback：换到另一个组，并在新组里重新走完整重试。
- 冷却 cooldown：把某个部署从所有请求的候选里摘掉。
"""

from __future__ import annotations

import json
import random
import sqlite3
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from llmgw.config import ConfigError, DeploymentCfg, LLMGWConfig, RetryWaitCfg, RouterCfg
from llmgw.models import Attempt, ChatRequest, Decision, FailureInfo
from llmgw.pricing import compute_cost, per_token_from_million
from llmgw.providers.base import Provider, ProviderError, ProviderResult

# v2 §5.3：这些失败是"请求的问题"，不是"部署的问题"，不计数、不冷却
NON_COUNTING_FAILURES = frozenset({"bad_request", "not_found", "context_window", "content_policy"})


# --------------------------------------------------------------------------
# 异常
# --------------------------------------------------------------------------


class AllModelsFailed(Exception):
    """一次 chat() 的所有候选组都失败了。"""

    def __init__(self, attempts: list[Attempt]) -> None:
        self.attempts = list(attempts)
        super().__init__(f"所有组都失败了（{len(self.attempts)} 次尝试）")


class DeadlineExceeded(Exception):
    """超出整个 chat() 的 deadline 预算。"""

    def __init__(self, attempts: list[Attempt]) -> None:
        self.attempts = list(attempts)
        super().__init__("超过 deadline 预算")


class AllCooledDown(Exception):
    """组内所有部署都在冷却中。"""

    def __init__(self, group: str, retry_after_s: float) -> None:
        self.group = group
        self.retry_after_s = retry_after_s
        super().__init__(f"组 '{group}' 所有部署都在冷却中（最早 {retry_after_s:.1f}s 后恢复）")


class GiveUp(Exception):
    """单个组放弃重试（交给 fallback 遍历）。"""

    def __init__(self, group: str, failure: FailureInfo) -> None:
        self.group = group
        self.failure = failure
        super().__init__(f"组 '{group}' 放弃：{failure.kind}")


# --------------------------------------------------------------------------
# 时钟（可注入假时钟，测试不真睡）
# --------------------------------------------------------------------------


class Clock:
    def now(self) -> float:  # monotonic 秒，用于 deadline / 耗时
        raise NotImplementedError

    def wall(self) -> float:  # unix 秒，用于冷却 TTL（跨进程共享）
        raise NotImplementedError

    def sleep(self, seconds: float) -> None:
        raise NotImplementedError


class RealClock(Clock):
    def now(self) -> float:
        return time.monotonic()

    def wall(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


class FakeClock(Clock):
    """now 与 wall 共用同一个递增时间；sleep 只推进时间、不真睡。"""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self._t = float(start)
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self._t

    def wall(self) -> float:
        return self._t

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self._t += seconds
            self.sleeps.append(seconds)

    def advance(self, seconds: float) -> None:
        self._t += seconds


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _event(
    kind: str,
    src: str | None,
    dst: str | None,
    depth: int | None,
    failure_kind: str | None,
    detail: dict,
) -> dict:
    return {
        "ts": _now_iso(),
        "kind": kind,
        "src": src,
        "dst": dst,
        "depth": depth,
        "failure_kind": failure_kind,
        "detail_json": json.dumps(detail, ensure_ascii=False),
    }


# --------------------------------------------------------------------------
# 决策与等待（v2 §3.2 / §3.3，纯函数）
# --------------------------------------------------------------------------


def compute_wait(
    info: FailureInfo, healthy_left: int, retry_n: int, wait_cfg: RetryWaitCfg
) -> float:
    """v2 §3.3：能换部署就不睡；否则守 Retry-After；再否则指数退避 + 抖动。"""
    if healthy_left >= 1:
        return 0.0
    if info.retry_after_s is not None:
        return max(0.0, min(info.retry_after_s, wait_cfg.retry_after_cap_s))
    exp = min(wait_cfg.max_s, wait_cfg.base_s * (2**retry_n))
    return max(wait_cfg.router_retry_after_s, exp) + random.uniform(0, wait_cfg.jitter_s)


def decide(
    info: FailureInfo,
    *,
    group_size: int,
    healthy_left: int,
    retry_n: int,
    remaining_s: float,
    router: RouterCfg,
    has_context_window_fallback: bool = False,
    has_content_policy_fallback: bool = False,
    can_retry_current: bool = True,
) -> Decision:
    """v2 §3.2 的 9 条规则，按顺序匹配，命中即返回。

    ``healthy_left`` 是"未试过且未冷却"的其它部署数；``can_retry_current``
    表示刚失败的部署本身是否仍可再试（没被本次失败冷却掉）。
    v2 的规则 6 与 §3.3/§10.1 的"单部署重试"有冲突：若组里只剩当前部署
    可试，就不该直接 fallback，而应守 Retry-After/退避再试它一次。
    """
    # 1/2/3：超长与内容拦截
    if info.kind == "context_window":
        return Decision(action="fallback" if has_context_window_fallback else "raise")
    if info.kind == "content_policy":
        return Decision(action="fallback" if has_content_policy_fallback else "raise")
    # 4：请求本身有问题，不重试不换
    if info.kind in ("bad_request", "not_found"):
        return Decision(action="raise")
    # 5：认证错误且组内只有一个部署
    if info.kind == "auth" and group_size == 1:
        return Decision(action="fallback")
    # 6：组内没有别的可换，且当前部署也不可再试（已冷却）→ 交给 fallback
    if healthy_left == 0 and not can_retry_current:
        return Decision(action="fallback")
    # 7：重试次数用尽
    if retry_n >= router.retries_allowed(info.kind):
        return Decision(action="fallback")
    # 8：剩余 deadline 不足以再等一次
    wait_s = compute_wait(info, healthy_left, retry_n, router.retry_wait)
    if wait_s >= remaining_s:
        return Decision(action="fallback")
    # 9：重试（有别的部署就换，没有就等一会儿再试同一个）
    return Decision(action="retry", wait_s=wait_s)


# --------------------------------------------------------------------------
# 冷却管理器（v2 §5）
# --------------------------------------------------------------------------


def _weighted_choice(deps: list[DeploymentCfg]) -> DeploymentCfg:
    weights = [max(d.weight, 0) for d in deps]
    if not any(weights):
        weights = [1] * len(deps)
    return random.choices(deps, weights=weights, k=1)[0]


class CooldownManager:
    """内存计数（allowed_fails / 错误率）+ SQLite 冷却状态（跨进程共享）。

    SQLite 表 ``cooldowns``：state ∈ {cooling, probing}, until_ts (unix), level。
    """

    def __init__(self, config: LLMGWConfig, db_path: str | Path, clock: Clock) -> None:
        self.config = config
        self.cfg = config.cooldown
        self.router = config.router
        self.db_path = Path(db_path)
        self.clock = clock
        self._fail: dict[tuple[str, str], list[float]] = defaultdict(list)
        self._calls: dict[str, deque[tuple[float, bool]]] = defaultdict(deque)
        self._probes: set[str] = set()

    # ---- SQLite ----

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _state(self, dep_id: str) -> tuple[str, float, int] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT state, until_ts, level FROM cooldowns WHERE deployment_id = ?",
                (dep_id,),
            ).fetchone()
            return (row["state"], float(row["until_ts"]), int(row["level"])) if row else None
        finally:
            conn.close()

    def _set(self, dep_id: str, state: str, until_ts: float, level: int, reason: str) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO cooldowns(deployment_id, state, until_ts, level, reason, updated_at)"
                " VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(deployment_id) DO UPDATE SET"
                " state=excluded.state, until_ts=excluded.until_ts, level=excluded.level,"
                " reason=excluded.reason, updated_at=excluded.updated_at",
                (dep_id, state, until_ts, level, reason, _now_iso()),
            )
            conn.commit()
        finally:
            conn.close()

    def _clear(self, dep_id: str) -> None:
        conn = self._connect()
        try:
            conn.execute("DELETE FROM cooldowns WHERE deployment_id = ?", (dep_id,))
            conn.commit()
        finally:
            conn.close()

    # ---- 查询 ----

    def is_cooled(self, dep_id: str) -> bool:
        """仍在冷却期内（尚未到期）。到期的 cooling 视为可探测。"""
        st = self._state(dep_id)
        return bool(st and st[0] == "cooling" and st[1] > self.clock.wall())

    def soonest_recovery(self, group: str) -> float:
        g = self.config.groups.get(group)
        if g is None:
            return 0.0
        now = self.clock.wall()
        times: list[float] = []
        for dep in g.deployments:
            st = self._state(dep.id)
            if st is None:
                continue
            if st[0] == "cooling" and st[1] > now:
                times.append(st[1] - now)
            else:
                times.append(0.0)  # 到期/探测中，随时可试
        return min(times) if times else 0.0

    def select(
        self, deployments: list[DeploymentCfg], exclude: set[str] | None = None
    ) -> DeploymentCfg | None:
        """simple-shuffle：在未冷却且未被本次请求试过的部署里加权随机；探测只放行一个。"""
        now = self.clock.wall()
        excluded = set(exclude or ())
        normal: list[DeploymentCfg] = []
        probes: list[DeploymentCfg] = []
        for dep in deployments:
            if dep.id in excluded:
                continue
            st = self._state(dep.id)
            if st is None:
                normal.append(dep)
            elif st[0] == "cooling" and st[1] > now:
                continue  # 仍在冷却
            elif dep.id not in self._probes:
                probes.append(dep)
        if normal:
            return _weighted_choice(normal)
        if probes:
            chosen = _weighted_choice(probes)
            st = self._state(chosen.id)
            level = st[2] if st else 0
            self._probes.add(chosen.id)
            self._set(chosen.id, "probing", now, level, "probe")
            return chosen
        if self.cfg.pick_anyway_when_all_cooled:
            pool = [d for d in deployments if d.id not in excluded]
            if pool:
                return _weighted_choice(pool)
        return None

    # ---- 计数 ----

    def _record_call(self, dep_id: str, now: float, ok: bool) -> None:
        dq = self._calls[dep_id]
        dq.append((now, ok))
        cutoff = now - self.cfg.error_rate.window_s
        while dq and dq[0][0] < cutoff:
            dq.popleft()
        while len(dq) > 1000:
            dq.popleft()

    def _base_duration(self, dep: DeploymentCfg, info: FailureInfo) -> float:
        """v2 §5.4：部署自配 > Retry-After（封顶）> 默认。"""
        if dep.cooldown_s is not None:
            return max(0.0, dep.cooldown_s)
        if info.retry_after_s is not None:
            cap = self.router.retry_wait.retry_after_cap_s
            return max(0.0, min(info.retry_after_s, cap))
        return max(0.0, self.cfg.default_s)

    def _cool(
        self,
        dep: DeploymentCfg,
        duration: float,
        level: int,
        reason: str,
        events: list[dict] | None,
    ) -> None:
        until = self.clock.wall() + duration
        self._set(dep.id, "cooling", until, level, reason)
        if events is not None:
            events.append(
                _event(
                    "cooldown_set",
                    dep.id,
                    None,
                    None,
                    reason,
                    {"duration_s": duration, "level": level},
                )
            )

    def _lone_protected(self, group_size: int) -> bool:
        return group_size <= 1 and self.cfg.error_rate.protect_lone_deployment

    def record_failure(
        self,
        dep: DeploymentCfg,
        info: FailureInfo,
        group_size: int,
        events: list[dict] | None = None,
    ) -> None:
        now = self.clock.wall()
        was_probe = dep.id in self._probes
        self._probes.discard(dep.id)
        if info.kind in NON_COUNTING_FAILURES:
            return  # 请求本身的问题：不计数、不冷却
        self._record_call(dep.id, now, False)

        if was_probe:
            # 探测失败：升级冷却时长（level+1）
            st = self._state(dep.id)
            level = (st[2] if st else 0) + 1
            base = self._base_duration(dep, info)
            duration = min(base * (self.cfg.escalate.factor**level), self.cfg.escalate.max_s)
            self._cool(dep, duration, level, f"probe_failed:{info.kind}", events)
            return

        st = self._state(dep.id)
        if st and st[0] == "cooling" and st[1] > now:
            return  # 已在冷却期内

        # allowed_fails：按类型计数，超过阈值就冷却
        times = self._fail[(dep.id, info.kind)]
        cutoff = now - self.cfg.fail_window_s
        times[:] = [t for t in times if t >= cutoff]
        times.append(now)
        allowed = self.cfg.allowed_fails.get(info.kind, self.cfg.allowed_fails.get("server", 3))
        if len(times) > allowed:
            self._cool(dep, self._base_duration(dep, info), 0, f"allowed_fails:{info.kind}", events)
            return

        # 错误率规则（单部署组默认受保护）
        if self._lone_protected(group_size):
            return
        calls = self._calls[dep.id]
        if len(calls) >= self.cfg.error_rate.min_calls:
            fails = sum(1 for _, ok in calls if not ok)
            if fails / len(calls) >= self.cfg.error_rate.threshold:
                self._cool(dep, self._base_duration(dep, info), 0, "error_rate", events)

    def record_success(self, dep: DeploymentCfg, events: list[dict] | None = None) -> None:
        self._probes.discard(dep.id)
        for key in [k for k in self._fail if k[0] == dep.id]:
            del self._fail[key]
        self._record_call(dep.id, self.clock.wall(), True)
        st = self._state(dep.id)
        if st is not None:
            self._clear(dep.id)
            if events is not None:
                events.append(
                    _event("cooldown_cleared", dep.id, None, None, "success", {"level": st[2]})
                )

    # ---- 演示/测试辅助 ----

    def force_cool_all(self, group: str, until_s: float) -> None:
        """把组内所有部署强制冷却 until_s 秒（演示与测试用）。"""
        g = self.config.groups.get(group)
        if g is None:
            return
        until = self.clock.wall() + until_s
        for dep in g.deployments:
            self._set(dep.id, "cooling", until, 0, "forced")


# --------------------------------------------------------------------------
# 运行器：单个组重试循环 + fallback 遍历（v2 §3.4 / §4.2）
# --------------------------------------------------------------------------


@dataclass
class GroupSuccess:
    result: ProviderResult
    deployment: DeploymentCfg
    group: str
    depth: int


class RetryRunner:
    def __init__(
        self,
        config: LLMGWConfig,
        providers: dict[str, Provider],
        cooldowns: CooldownManager,
        clock: Clock,
    ) -> None:
        self.config = config
        self.providers = providers
        self.cooldowns = cooldowns
        self.clock = clock

    def _provider(self, dep: DeploymentCfg) -> Provider:
        provider = self.providers.get(dep.provider)
        if provider is None:
            raise ConfigError([f"provider '{dep.provider}' 未注册（部署 {dep.id}）"])
        return provider

    def _ms(self, t0: float) -> int:
        return int((self.clock.now() - t0) * 1000)

    def _count_healthy(self, deployments: list[DeploymentCfg], exclude: set[str]) -> int:
        return sum(
            1 for d in deployments if d.id not in exclude and not self.cooldowns.is_cooled(d.id)
        )

    def run_group(
        self,
        req: ChatRequest,
        group_name: str,
        *,
        hop: int,
        deadline: float,
        attempts: list[Attempt],
        events: list[dict],
        timeout_s: float | None = None,
        stage: str = "main",
    ) -> GroupSuccess:
        group = self.config.groups.get(group_name)
        if group is None or not group.deployments:
            raise ConfigError([f"组 '{group_name}' 没有可用的部署"])
        deployments = group.deployments
        tried: set[str] = set()
        retry_n = 0
        while True:
            remaining = deadline - self.clock.now()
            if remaining <= 0:
                raise DeadlineExceeded(attempts)
            dep = self.cooldowns.select(deployments, exclude=tried)
            if dep is None:
                # 没有"未试过"的候选了：允许重试同一个部署（§10.1 单部署重试）
                dep = self.cooldowns.select(deployments, exclude=set())
            if dep is None:
                raise AllCooledDown(group_name, self.cooldowns.soonest_recovery(group_name))
            timeout = min(
                timeout_s if timeout_s is not None else self.config.router.timeout_s, remaining
            )
            t_call = self.clock.now()
            try:
                result = self._provider(dep).call(
                    dep,
                    req,
                    timeout_s=timeout,
                    connect_timeout_s=self.config.router.connect_timeout_s,
                )
            except ProviderError as e:
                latency_ms = self._ms(t_call)
                # 先记账，再决策（v2 §3.4）
                self.cooldowns.record_failure(
                    dep, e.failure, group_size=len(deployments), events=events
                )
                tried.add(dep.id)
                healthy_left = self._count_healthy(deployments, tried)
                decision = decide(
                    e.failure,
                    group_size=len(deployments),
                    healthy_left=healthy_left,
                    retry_n=retry_n,
                    remaining_s=deadline - self.clock.now(),
                    router=self.config.router,
                    has_context_window_fallback=bool(
                        self.config.router.context_window_fallbacks.get(group_name)
                    ),
                    has_content_policy_fallback=bool(
                        self.config.router.content_policy_fallbacks.get(group_name)
                    ),
                    can_retry_current=not self.cooldowns.is_cooled(dep.id),
                )
                attempts.append(
                    Attempt(
                        hop=hop,
                        group=group_name,
                        deployment_id=dep.id,
                        retry_n=retry_n,
                        ok=False,
                        failure=e.failure,
                        wait_before_next_s=decision.wait_s,
                        latency_ms=latency_ms,
                        stage=stage,
                    )
                )
                if decision.action == "raise":
                    raise
                if decision.action == "fallback":
                    raise GiveUp(group_name, e.failure) from e
                retry_n += 1
                if decision.wait_s > 0:
                    self.clock.sleep(decision.wait_s)
                continue

            latency_ms = self._ms(t_call)
            self.cooldowns.record_success(dep, events=events)
            price = per_token_from_million(dep.price_map())
            cost_usd, cost_status = compute_cost(
                result.usage, price, provider_cost=result.provider_cost
            )
            attempts.append(
                Attempt(
                    hop=hop,
                    group=group_name,
                    deployment_id=dep.id,
                    retry_n=retry_n,
                    ok=True,
                    failure=None,
                    wait_before_next_s=0.0,
                    latency_ms=latency_ms,
                    usage=result.usage,
                    cost_usd=cost_usd,
                    cost_status=cost_status,
                    stage=stage,
                )
            )
            return GroupSuccess(result=result, deployment=dep, group=group_name, depth=hop)

    def run_with_fallbacks(
        self,
        req: ChatRequest,
        group_name: str,
        *,
        hop: int = 0,
        visited: set[str] | None = None,
        attempts: list[Attempt],
        events: list[dict],
        deadline: float,
        timeout_s: float | None = None,
        stage: str = "main",
    ) -> GroupSuccess:
        visited = set(visited or ()) | {group_name}
        try:
            return self.run_group(
                req,
                group_name,
                hop=hop,
                deadline=deadline,
                attempts=attempts,
                events=events,
                timeout_s=timeout_s,
                stage=stage,
            )
        except (GiveUp, AllCooledDown) as e:
            failure = e.failure if isinstance(e, GiveUp) else None
            kind = failure.kind if failure else None
            targets = self.config.fallback_targets(group_name, kind, task=req.task)
            for target in targets:
                if target.group in visited:
                    continue  # 防止 A→B→A 环
                if hop + 1 > self.config.router.max_fallbacks:
                    break  # 链太长，拖死 deadline
                overrides = target.overrides()
                events.append(
                    _event(
                        "fallback",
                        group_name,
                        target.group,
                        hop + 1,
                        kind,
                        {"overrides": overrides},
                    )
                )
                new_req = req.model_copy(update=overrides) if overrides else req
                try:
                    return self.run_with_fallbacks(
                        new_req,
                        target.group,
                        hop=hop + 1,
                        visited=visited,
                        attempts=attempts,
                        events=events,
                        deadline=deadline,
                        timeout_s=timeout_s,
                        stage=stage,
                    )
                except (AllModelsFailed, AllCooledDown, ProviderError):
                    continue  # 这个目标也不行，试下一个
            if isinstance(e, AllCooledDown) and not targets:
                raise  # §5.5：组也没有 fallback，把 retry_after_s 带给调用方
            raise AllModelsFailed(attempts) from e
