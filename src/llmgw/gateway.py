"""Gateway.chat() 主流程（T1.4 最小：single 策略、无缓存、无重试/fallback）。

- 解析路由 → single 策略的 primary 组。
- 组内按 weight 加权随机选一个部署，调 provider。
- 计算成本 → 入库（calls + attempts，同一事务）→ 返回 ChatResponse。
- 失败同样入库（ok=0），再抛 AllModelsFailed。
"""

from __future__ import annotations

import json
import random
import uuid
from datetime import UTC, datetime
from time import monotonic

from llmgw.config import ConfigError, DeploymentCfg, LLMGWConfig, TaskCfg
from llmgw.models import Attempt, ChatRequest, ChatResponse, FailureInfo
from llmgw.pricing import compute_cost, per_token_from_million
from llmgw.providers.base import Provider, ProviderError
from llmgw.resilience import AllModelsFailed
from llmgw.store import Store


def now_iso() -> str:
    """UTC 的 ISO8601 字符串（§0.2 共同约定）。"""
    return datetime.now(UTC).isoformat()


def _weighted_choice(deps: list[DeploymentCfg]) -> DeploymentCfg:
    weights = [max(d.weight, 0) for d in deps]
    if not any(weights):
        weights = [1] * len(deps)
    return random.choices(deps, weights=weights, k=1)[0]


class Gateway:
    def __init__(
        self,
        config: LLMGWConfig,
        providers: dict[str, Provider] | None = None,
        store: Store | None = None,
    ) -> None:
        self.config = config
        self.providers = providers or {}
        self.store = store or Store()

    # ---- 对外入口 ----

    def chat(self, req: ChatRequest) -> ChatResponse:
        trace_id = uuid.uuid4().hex
        t0 = monotonic()
        task = self._resolve_task(req.task)
        group_name = task.primary
        assert group_name is not None  # _resolve_task 已保证
        dep = self._select(group_name)
        route_reason = f"single:{group_name}"

        try:
            result = self._call_provider(dep, req)
        except ProviderError as e:
            latency_ms = self._ms(t0)
            attempt = self._attempt(
                group_name, dep, retry_n=0, ok=False, failure=e.failure, latency_ms=latency_ms
            )
            self.store.record(
                self._call_row(
                    trace_id, req, "main", group_name, dep.id, ok=False,
                    error_kind=e.failure.kind, cost_usd=0.0, latency_ms=latency_ms,
                    route_reason=route_reason,
                ),
                [self._attempt_row(attempt)],
            )
            raise AllModelsFailed([attempt]) from e

        latency_ms = self._ms(t0)
        price = per_token_from_million(dep.price_map())
        cost_usd, cost_status = compute_cost(result.usage, price)
        attempt = self._attempt(
            group_name, dep, retry_n=0, ok=True, failure=None, latency_ms=latency_ms,
            usage=result.usage, cost_usd=cost_usd, cost_status=cost_status,
        )
        self.store.record(
            self._call_row(
                trace_id, req, "main", group_name, dep.id, ok=True, error_kind=None,
                cost_usd=cost_usd, latency_ms=latency_ms, route_reason=route_reason,
            ),
            [self._attempt_row(attempt)],
        )
        return ChatResponse(
            text=result.text,
            model=result.model,
            usage=result.usage,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            local_cache_hit=False,
            fallback_used=False,
            attempts=[attempt],
            route_reason=route_reason,
            final_group=group_name,
            final_deployment_id=dep.id,
        )

    # ---- 内部 ----

    def _resolve_task(self, name: str) -> TaskCfg:
        task = self.config.tasks.get(name) or self.config.tasks.get("_default")
        if task is None:
            raise ConfigError([f"task '{name}' 未定义，且没有 _default 任务"])
        if task.policy != "single":
            raise ConfigError([f"T1.4 只支持 single 策略，task '{name}' 是 {task.policy}"])
        if not task.primary:
            raise ConfigError([f"task '{name}' 缺 primary 组"])
        return task

    def _select(self, group_name: str) -> DeploymentCfg:
        group = self.config.groups.get(group_name)
        if group is None or not group.deployments:
            raise ConfigError([f"组 '{group_name}' 没有可用的部署"])
        return _weighted_choice(group.deployments)

    def _call_provider(self, dep: DeploymentCfg, req: ChatRequest):
        provider = self.providers.get(dep.provider)
        if provider is None:
            raise ConfigError([f"provider '{dep.provider}' 未注册（组内部署 {dep.id}）"])
        return provider.call(dep, req, timeout_s=self.config.router.timeout_s)

    @staticmethod
    def _ms(t0: float) -> int:
        return int((monotonic() - t0) * 1000)

    @staticmethod
    def _attempt(
        group: str,
        dep: DeploymentCfg,
        *,
        retry_n: int,
        ok: bool,
        failure: FailureInfo | None,
        latency_ms: int,
        usage=None,
        cost_usd: float = 0.0,
        cost_status: str = "ok",
    ) -> Attempt:
        return Attempt(
            hop=0, group=group, deployment_id=dep.id, retry_n=retry_n, ok=ok,
            failure=failure, latency_ms=latency_ms, usage=usage,
            cost_usd=cost_usd, cost_status=cost_status,
        )

    def _call_row(
        self,
        trace_id: str,
        req: ChatRequest,
        stage: str,
        start_group: str,
        final_deployment_id: str,
        *,
        ok: bool,
        error_kind: str | None,
        cost_usd: float,
        latency_ms: int,
        route_reason: str,
    ) -> dict:
        return {
            "trace_id": trace_id,
            "ts": now_iso(),
            "task": req.task,
            "stage": stage,
            "start_group": start_group,
            "final_group": start_group,
            "final_deployment_id": final_deployment_id,
            "ok": int(ok),
            "error_kind": error_kind,
            "cost_usd": cost_usd,
            "latency_ms": latency_ms,
            "local_cache_hit": 0,
            "fallback_depth": 0,
            "route_reason": route_reason,
            "metadata_json": json.dumps(req.metadata, ensure_ascii=False),
        }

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
