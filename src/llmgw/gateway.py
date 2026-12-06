"""Gateway.chat() 主流程。

T1.4 是最小的 single 无重试流程；T1.5~T1.7 接入重试 / fallback / 冷却：
- 解析路由 → single 策略的 primary 组。
- 由 :class:`~llmgw.resilience.RetryRunner` 走"组内重试 → 换组 fallback"。
- 计价入库（calls + attempts + routing_events，同一事务）；失败的调用也入库。
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

from llmgw.config import ConfigError, LLMGWConfig, TaskCfg
from llmgw.models import Attempt, ChatRequest, ChatResponse
from llmgw.providers.base import Provider, ProviderError
from llmgw.resilience import (
    AllCooledDown,
    AllModelsFailed,
    Clock,
    CooldownManager,
    DeadlineExceeded,
    RealClock,
    RetryRunner,
)
from llmgw.store import Store


def now_iso() -> str:
    """UTC 的 ISO8601 字符串（§0.2 共同约定）。"""
    return datetime.now(UTC).isoformat()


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

    # ---- 对外入口 ----

    def chat(self, req: ChatRequest) -> ChatResponse:
        trace_id = uuid.uuid4().hex
        t0 = self.clock.now()
        task = self._resolve_task(req.task)
        start_group = task.primary
        assert start_group is not None  # _resolve_task 已保证

        attempts: list[Attempt] = []
        events: list[dict] = []
        deadline = t0 + self.config.router.deadline_s
        ok = False
        error_kind: str | None = None
        record = False
        depth = 0
        final_group = start_group
        final_deployment_id = ""

        try:
            success = self.runner.run_with_fallbacks(
                req,
                start_group,
                hop=0,
                visited=set(),
                attempts=attempts,
                events=events,
                deadline=deadline,
            )
            final_group = success.group
            final_deployment_id = success.deployment.id
            depth = success.depth
            ok = True
            record = True
            return ChatResponse(
                text=success.result.text,
                model=success.result.model,
                usage=success.result.usage,
                cost_usd=sum(a.cost_usd for a in attempts),
                latency_ms=self._ms(t0),
                local_cache_hit=False,
                fallback_used=depth > 0,
                fallback_depth=depth,
                attempts=list(attempts),
                route_reason=f"single:{start_group}"
                + (f"->{final_group}" if depth else ""),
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
                    "fallback_depth": depth,
                    "route_reason": f"single:{start_group}"
                    + (f"->{final_group}" if depth else ""),
                    "metadata_json": json.dumps(req.metadata, ensure_ascii=False),
                }
                self.store.record(
                    call, [self._attempt_row(a) for a in attempts], events
                )

    # ---- 内部 ----

    def _resolve_task(self, name: str) -> TaskCfg:
        task = self.config.tasks.get(name) or self.config.tasks.get("_default")
        if task is None:
            raise ConfigError([f"task '{name}' 未定义，且没有 _default 任务"])
        if task.policy != "single":
            raise ConfigError([f"目前只支持 single 策略，task '{name}' 是 {task.policy}"])
        if not task.primary:
            raise ConfigError([f"task '{name}' 缺 primary 组"])
        return task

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
