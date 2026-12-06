"""共享测试构造器：用少量代码搭出 v2 §8 形状的配置。"""

from __future__ import annotations

import pytest

from llmgw.config import (
    CooldownCfg,
    DeploymentCfg,
    FallbackTarget,
    GroupCfg,
    LLMGWConfig,
    ProviderCfg,
    RouterCfg,
    TaskCfg,
)


class Builder:
    @staticmethod
    def dep(
        dep_id: str,
        *,
        model: str = "m",
        weight: int = 1,
        price: dict | None = None,
        provider: str = "fake",
        cooldown_s: float | None = None,
    ) -> DeploymentCfg:
        return DeploymentCfg(
            id=dep_id,
            provider=provider,
            model=model,
            weight=weight,
            cooldown_s=cooldown_s,
            price=price if price is not None else {"input": 10.0, "output": 50.0},
        )

    @staticmethod
    def fb(*targets) -> list[FallbackTarget]:
        return [FallbackTarget.coerce(t) for t in targets]

    @staticmethod
    def cfg(
        groups: dict[str, list[DeploymentCfg]],
        *,
        router: RouterCfg | None = None,
        cooldown: CooldownCfg | None = None,
        tasks: dict[str, TaskCfg] | None = None,
    ) -> LLMGWConfig:
        default_task = next(iter(groups))
        return LLMGWConfig(
            providers={"fake": ProviderCfg(kind="fake")},
            groups={name: GroupCfg(deployments=list(deps)) for name, deps in groups.items()},
            router=router or RouterCfg(),
            cooldown=cooldown or CooldownCfg(),
            tasks=tasks or {"_default": TaskCfg(policy="single", primary=default_task)},
        )


@pytest.fixture
def build() -> Builder:
    return Builder()
