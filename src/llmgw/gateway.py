"""Gateway.chat() 主流程。

- 解析任务策略（single / gate / cascade）→ 得到 :class:`~llmgw.routing.RoutePlan`。
- 由 :class:`~llmgw.resilience.RetryRunner` 统一走"组内重试 → 换组 fallback"。
  策略层只决定走哪一组、是否升级，不自带重试循环。
- 计价入库（calls + attempts + routing_events，同一事务）；失败的调用也入库。
- 本地精确缓存命中时只写一行 calls（不写 attempts）。
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

from llmgw.cache import CacheStore, cache_key
from llmgw.config import ConfigError, LLMGWConfig, TaskCfg
from llmgw.models import Attempt, ChatRequest, ChatResponse
from llmgw.providers.base import Provider, ProviderError
from llmgw.resilience import (
    AllCooledDown,
    AllModelsFailed,
    Clock,
    CooldownManager,
    DeadlineExceeded,
    GroupSuccess,
    RealClock,
    RetryRunner,
    _event,
)
from llmgw.routing import (
    RoutePlan,
    gate_prompt_for,
    parse_gate_verdict,
    plan_for,
    validate_output,
)
from llmgw.store import Store


def now_iso() -> str:
    """UTC 的 ISO8601 字符串（§0.2 共同约定）。"""
    return datetime.now(UTC).isoformat()


def _route_event(kind: str, src: str | None, dst: str | None, detail: str | None) -> dict:
    """策略层事件：gate 判定 / cascade 升级。detail 进 detail_json，不占 failure_kind。"""
    return _event(kind, src, dst, None, None, {"detail": detail} if detail else {})


class Gateway:
    def __init__(
        self,
        config: LLMGWConfig,
        providers: dict[str, Provider] | None = None,
        store: Store | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.config = config
        self.providers = providers or {}
        self.store = store or Store()
        self.clock = clock or RealClock()
        self.cooldowns = CooldownManager(config, self.store.db_path, self.clock)
        self.runner = RetryRunner(config, self.providers, self.cooldowns, self.clock)
        self.cache = (
            CacheStore(self.store.db_path, config.cache.ttl_s, self.clock)
            if config.cache.enabled
            else None
        )

    # ---- 对外入口 ----

    def chat(self, req: ChatRequest) -> ChatResponse:
        trace_id = uuid.uuid4().hex
        t0 = self.clock.now()
        _, plan = self._resolve_task(req.task)
        start_group = plan.start_group

        attempts: list[Attempt] = []
        events: list[dict] = []
        deadline = t0 + self.config.router.deadline_s
        ok = False
        error_kind: str | None = None
        record = False
        depth = 0
        final_group = start_group
        final_deployment_id = ""

        # 本地精确缓存：只在显式开启时查（cache.enabled 由校验保证与实现一致）
        want_cache = self.cache is not None and req.cache is not False
        key = cache_key(req.task, start_group, req) if want_cache else None
        if key is not None and self.cache is not None:
            hit = self.cache.get(key)
            if hit is not None:
                self.store.record(
                    self._cache_call_row(trace_id, req, start_group, hit, self._ms(t0)),
                    [],
                    [],
                )
                return ChatResponse(
                    text=hit.text,
                    model=hit.model,
                    usage=hit.usage,
                    cost_usd=0.0,
                    latency_ms=self._ms(t0),
                    local_cache_hit=True,
                    fallback_used=False,
                    attempts=[],
                    route_reason=f"cache:{start_group}",
                    final_group=start_group,
                    final_deployment_id=hit.deployment_id,
                )

        route_reason = f"single:{start_group}"
        try:
            success = self._route(req, plan, attempts, events, deadline)
            final_group = success.group
            final_deployment_id = success.deployment.id
            depth = success.depth
            ok = True
            record = True
            route_reason = self._route_reason(plan, start_group, final_group)
            if key is not None and self.cache is not None and attempts:
                last = attempts[-1]
                self.cache.put(
                    key,
                    task=req.task,
                    group=success.group,
                    deployment_id=success.deployment.id,
                    model=success.result.model,
                    text=success.result.text,
                    usage=success.result.usage,
                    cost_usd=last.cost_usd,
                    cost_status=last.cost_status,
                )
            return ChatResponse(
                text=success.result.text,
                model=success.result.model,
                usage=success.result.usage,
                cost_usd=sum(a.cost_usd for a in attempts),
                latency_ms=self._ms(t0),
                local_cache_hit=False,
                fallback_used=plan.policy != "single" or depth > 0,
                fallback_depth=depth,
                attempts=list(attempts),
                route_reason=route_reason,
                final_group=final_group,
                final_deployment_id=final_deployment_id,
            )
        except ConfigError:
            raise  # 配置错误不落库（与 T1.4 行为一致）
        except ProviderError as e:
            record = True
            error_kind = e.failure.kind
            raise
        except AllModelsFailed as e:
            record = True
            if e.attempts and e.attempts[-1].failure is not None:
                error_kind = e.attempts[-1].failure.kind
            raise
        except AllCooledDown:
            record = True
            error_kind = "rate_limit"
            raise
        except DeadlineExceeded:
            record = True
            error_kind = "timeout"
            raise
        finally:
            if record:
                if attempts:
                    final_group = attempts[-1].group
                    final_deployment_id = attempts[-1].deployment_id
                latency_ms = self._ms(t0)
                call = {
                    "trace_id": trace_id,
                    "ts": now_iso(),
                    "task": req.task,
                    "stage": "main",
                    "start_group": start_group,
                    "final_group": final_group,
                    "final_deployment_id": final_deployment_id,
                    "ok": int(ok),
                    "error_kind": error_kind,
                    "cost_usd": sum(a.cost_usd for a in attempts),
                    "latency_ms": latency_ms,
                    "local_cache_hit": 0,
                    "saved_usd": 0.0,
                    "fallback_depth": depth,
                    "route_reason": route_reason,
                    "metadata_json": json.dumps(req.metadata, ensure_ascii=False),
                }
                self.store.record(call, [self._attempt_row(a) for a in attempts], events)

    # ---- 内部 ----

    def _route(
        self,
        req: ChatRequest,
        plan: RoutePlan,
        attempts: list[Attempt],
        events: list[dict],
        deadline: float,
    ) -> GroupSuccess:
        """按策略执行；判定与升级各走一次完整的重试/fallback。"""
        timeout_s = self.config.task_timeout_s(req.task)

        if plan.policy == "single":
            return self.runner.run_with_fallbacks(
                req,
                plan.start_group,
                hop=0,
                visited=set(),
                attempts=attempts,
                events=events,
                deadline=deadline,
                timeout_s=timeout_s,
            )

        if plan.policy == "gate":
            hard = self._run_gate(req, plan, attempts, events, deadline, timeout_s)
            group = plan.upgrade_group if hard else plan.start_group
            target = group or plan.start_group
            if plan.upgrade_group and group != plan.start_group:
                events.append(
                    _route_event("gate", plan.gate_group or plan.start_group, target, "hard")
                )
            return self.runner.run_with_fallbacks(
                req,
                target,
                hop=0,
                visited=set(),
                attempts=attempts,
                events=events,
                deadline=deadline,
                timeout_s=timeout_s,
            )

        if plan.policy == "cascade":
            return self._run_cascade(req, plan, attempts, events, deadline, timeout_s)

        raise ConfigError([f"未实现的策略: {plan.policy}"])

    def _run_gate(
        self,
        req: ChatRequest,
        plan: RoutePlan,
        attempts: list[Attempt],
        events: list[dict],
        deadline: float,
        timeout_s: float | None,
    ) -> bool:
        """用便宜模型判难度，返回是否困难。判定失败时按"困难"保守处理。"""
        task_cfg = self._task_cfg(req.task)
        gate_req = req.model_copy(update={"messages": gate_prompt_for(task_cfg, req)})
        try:
            result = self.runner.run_with_fallbacks(
                gate_req,
                plan.gate_group or plan.start_group,
                hop=0,
                visited=set(),
                attempts=attempts,
                events=events,
                deadline=deadline,
                timeout_s=timeout_s,
                stage="gate",
            )
        except (AllModelsFailed, AllCooledDown, DeadlineExceeded, ProviderError) as e:
            events.append(_route_event("gate_failed", plan.gate_group, None, type(e).__name__))
            return True  # 判不了就当难题，宁可多花钱
        verdict = parse_gate_verdict(result.result.text)
        events.append(
            _route_event(
                "gate_verdict",
                plan.gate_group,
                plan.upgrade_group if verdict else plan.start_group,
                "hard" if verdict else "easy",
            )
        )
        return verdict

    def _run_cascade(
        self,
        req: ChatRequest,
        plan: RoutePlan,
        attempts: list[Attempt],
        events: list[dict],
        deadline: float,
        timeout_s: float | None,
    ) -> GroupSuccess:
        """便宜组先答；校验不过则升级。升级后不再校验（否则会死循环）。"""
        first = self.runner.run_with_fallbacks(
            req,
            plan.start_group,
            hop=0,
            visited=set(),
            attempts=attempts,
            events=events,
            deadline=deadline,
            timeout_s=timeout_s,
        )
        check = validate_output(plan.validator, first.result.text)
        if check.ok:
            events.append(_route_event("cascade_pass", plan.start_group, None, "ok"))
            return first
        if plan.upgrade_group is None:
            events.append(_route_event("cascade_fail", plan.start_group, None, check.reason))
            return first  # 没有升级目标，把首答交出去
        events.append(
            _route_event("cascade_escalate", plan.start_group, plan.upgrade_group, check.reason)
        )
        upgraded = self.runner.run_with_fallbacks(
            req,
            plan.upgrade_group,
            hop=first.depth + 1,
            visited={plan.start_group},
            attempts=attempts,
            events=events,
            deadline=deadline,
            timeout_s=timeout_s,
        )
        return GroupSuccess(
            result=upgraded.result,
            deployment=upgraded.deployment,
            group=upgraded.group,
            depth=upgraded.depth,
        )

    def _task_cfg(self, name: str) -> TaskCfg:
        task = self.config.tasks.get(name) or self.config.tasks.get("_default")
        if task is None:
            raise ConfigError([f"task '{name}' 未定义，且没有 _default 任务"])
        return task

    @staticmethod
    def _route_reason(plan: RoutePlan, start_group: str, final_group: str) -> str:
        if plan.policy == "single":
            return f"single:{start_group}" + (
                f"->{final_group}" if final_group != start_group else ""
            )
        if plan.policy == "gate":
            via = "easy" if final_group == plan.start_group else "hard"
            return f"gate:{via}->{final_group}"
        if plan.policy == "cascade":
            if final_group == plan.start_group:
                return f"cascade:{plan.start_group}"
            return f"cascade:{plan.start_group}->{final_group}"
        return f"{plan.policy}:{final_group}"

    def _cache_call_row(
        self, trace_id: str, req: ChatRequest, group: str, hit, latency_ms: int
    ) -> dict:
        """命中缓存：写一行 calls，不写 attempts（没有真实的厂商请求）。

        ``saved_usd`` 记的是"当时那次真实调用花了多少"，这样看板能直接对账。
        """
        return {
            "trace_id": trace_id,
            "ts": now_iso(),
            "task": req.task,
            "stage": "main",
            "start_group": group,
            "final_group": group,
            "final_deployment_id": hit.deployment_id,
            "ok": 1,
            "error_kind": None,
            "cost_usd": 0.0,
            "latency_ms": latency_ms,
            "local_cache_hit": 1,
            "saved_usd": float(hit.cost_usd),
            "fallback_depth": 0,
            "route_reason": f"cache:{group}",
            "metadata_json": json.dumps(req.metadata, ensure_ascii=False),
        }

    def _resolve_task(self, name: str) -> tuple[TaskCfg, RoutePlan]:
        """解析任务与路由计划；策略参数不齐时在发请求之前就报错。"""
        task = self._task_cfg(name)
        plan = plan_for(name, task)
        return task, plan

    def _ms(self, t0: float) -> int:
        return int((self.clock.now() - t0) * 1000)

    @staticmethod
    def _attempt_row(a: Attempt) -> dict:
        f = a.failure
        u = a.usage
        return {
            "ts": now_iso(),
            "hop": a.hop,
            "grp": a.group,
            "deployment_id": a.deployment_id,
            "retry_n": a.retry_n,
            "stage": a.stage,
            "ok": int(a.ok),
            "error_kind": f.kind if f else None,
            "status_code": f.status if f else None,
            "retry_after_s": f.retry_after_s if f else None,
            "wait_before_next_s": a.wait_before_next_s,
            "latency_ms": a.latency_ms,
            "input_tokens": u.input_tokens if u else None,
            "output_tokens": u.output_tokens if u else None,
            "cache_read_tokens": u.cache_read_tokens if u else None,
            "cache_write_tokens": u.cache_write_tokens if u else None,
            "cost_usd": a.cost_usd,
            "cost_status": a.cost_status,
            "price_version": None,
        }
