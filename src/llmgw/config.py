"""llmgw 配置：YAML 加载 + pydantic 校验（v2 §8 格式）。

- 校验逻辑与探针 ``probes/validate_config.py`` 对齐，并改为结构化 pydantic 模型。
- 校验失败抛 :class:`ConfigError`，带可读的错误列表。
- 密钥只从环境变量读取：``api_key_env`` 存的是变量名，加载时不检查（启动时
  Gateway 按"被用到的 provider"再查一次，fake 除外）。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

DEFAULT_TIMEOUT_S = 30.0
DEFAULT_DEADLINE_S = 60.0
DEFAULT_MAX_FALLBACKS = 0


class ConfigError(ValueError):
    """配置不可用；message 里带可读的错误列表。"""

    def __init__(self, errors: list[str]) -> None:
        self.errors = list(errors)
        super().__init__("\n".join(f"- {e}" for e in self.errors))

    def __str__(self) -> str:  # noqa: D105
        return f"配置校验失败（{len(self.errors)} 项）：\n" + "\n".join(
            f"  - {e}" for e in self.errors
        )


class ProviderCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str  # openai_compat | anthropic | fake
    base_url: str | None = None
    api_key_env: str | None = None  # 只存环境变量名，代码里不出现 key


class DeploymentCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    provider: str
    model: str
    weight: int = 1
    cooldown_s: float | None = None  # 可选：覆盖全局冷却时长
    price: dict[str, Any] = Field(default_factory=dict)  # 原样保留，价格校验在 validate 做

    def price_map(self) -> dict[str, float | bool | None]:
        p = self.price or {}
        out: dict[str, float | bool | None] = {
            "input": float(p.get("input", 0.0) or 0.0),
            "output": float(p.get("output", 0.0) or 0.0),
            "cache_read": p.get("cache_read"),
            "cache_write": p.get("cache_write"),
            "free": bool(p.get("free", False)),
        }
        for key in ("cache_read", "cache_write"):
            if out[key] is not None:
                out[key] = float(out[key])
        return out


class GroupCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deployments: list[DeploymentCfg] = Field(default_factory=list)

    @property
    def deployment_ids(self) -> list[str]:
        return [d.id for d in self.deployments]


class FallbackTarget(BaseModel):
    """fallback 目标项：字符串（组名）或带覆盖参数（{group: x, temperature: 0, ...}）。"""

    model_config = ConfigDict(extra="allow")

    group: str
    temperature: float | None = None
    max_tokens: int | None = None

    @classmethod
    def coerce(cls, item: Any) -> FallbackTarget:
        if isinstance(item, FallbackTarget):
            return item
        if isinstance(item, str):
            return cls(group=item)
        if isinstance(item, dict):
            if "group" not in item:
                raise ConfigError([f"fallback 目标项缺 'group' 字段: {item}"])
            data = dict(item)
            return cls.model_validate(data)
        raise ConfigError([f"fallback 目标项类型不支持: {item!r}"])

    def overrides(self) -> dict[str, Any]:
        ov = {}
        if self.temperature is not None:
            ov["temperature"] = self.temperature
        if self.max_tokens is not None:
            ov["max_tokens"] = self.max_tokens
        return ov


class RetryWaitCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_s: float = 0.5
    max_s: float = 8.0
    jitter_s: float = 0.75
    retry_after_cap_s: float = 60.0
    router_retry_after_s: float = 0.0


class RouterCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    num_retries: int = 2
    retry_policy: dict[str, int] = Field(default_factory=dict)
    retry_wait: RetryWaitCfg = Field(default_factory=RetryWaitCfg)
    timeout_s: float = DEFAULT_TIMEOUT_S
    connect_timeout_s: float = 3.0
    deadline_s: float = DEFAULT_DEADLINE_S
    # 组名 → 有序备用组列表（元素可为组名字符串或 {group: x, temperature: 0, max_tokens: 512}）
    fallbacks: dict[str, list[FallbackTarget]] = Field(default_factory=dict)
    context_window_fallbacks: dict[str, list[FallbackTarget]] = Field(default_factory=dict)
    content_policy_fallbacks: dict[str, list[FallbackTarget]] = Field(default_factory=dict)
    default_fallbacks: list[FallbackTarget] = Field(default_factory=list)
    max_fallbacks: int = DEFAULT_MAX_FALLBACKS

    def retries_allowed(self, kind: str) -> int:
        """v2 §3.2：retry_policy[kind] 若有则用之，否则 num_retries。"""
        return self.retry_policy.get(kind, self.num_retries)


class EscalateCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factor: float = 2.0
    max_s: float = 300.0


class ErrorRateCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    window_s: float = 60.0
    min_calls: int = 10
    threshold: float = 0.5
    protect_lone_deployment: bool = True


class CooldownCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_s: float = 5.0
    escalate: EscalateCfg = Field(default_factory=EscalateCfg)
    allowed_fails: dict[str, int] = Field(
        default_factory=lambda: {"timeout": 5, "rate_limit": 2, "server": 3, "auth": 0}
    )
    fail_window_s: float = 60.0
    error_rate: ErrorRateCfg = Field(default_factory=ErrorRateCfg)
    pick_anyway_when_all_cooled: bool = False


class CacheCfg(BaseModel):
    """本地缓存配置。``cache.py`` 尚未实现（plan.md 阶段 B），
    ``enabled: true`` 会在加载时被拒绝，避免"配了以为开了"。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    ttl_s: int = 604_800


class TaskCfg(BaseModel):
    """任务级路由策略。group 名字段：single 用 primary；gate 用 gate_model/easy_model/hard_model；
    cascade 用 first/escalate_to。所有字段可选，缺什么校验什么（在 validate 中报可读错误）。"""

    model_config = ConfigDict(extra="allow")

    policy: str = "single"
    primary: str | None = None
    gate_model: str | None = None
    easy_model: str | None = None
    hard_model: str | None = None
    gate_prompt: str | None = None
    gate_chars: int = 800
    audit_rate: float = 0.0
    first: str | None = None
    escalate_to: str | None = None
    validator: str | None = None
    fallbacks: list[str] | None = None
    timeout_s: float | None = None


class LLMGWConfig(BaseModel):
    """完整配置根模型。用 ``load_config`` 加载。"""

    model_config = ConfigDict(extra="forbid")

    providers: dict[str, ProviderCfg] = Field(default_factory=dict)
    groups: dict[str, GroupCfg] = Field(default_factory=dict)
    router: RouterCfg = Field(default_factory=RouterCfg)
    cooldown: CooldownCfg = Field(default_factory=CooldownCfg)
    cache: CacheCfg = Field(default_factory=CacheCfg)
    tasks: dict[str, TaskCfg] = Field(default_factory=dict)

    # ---- 便捷访问 ----

    def group_names(self) -> set[str]:
        return set(self.groups)

    def all_deployments(self) -> list[DeploymentCfg]:
        return [d for g in self.groups.values() for d in g.deployments]

    def group_size(self, name: str) -> int:
        return len(self.groups[name].deployments) if name in self.groups else 0

    def fallback_targets(
        self, group: str, kind: str | None = None, task: str | None = None
    ) -> list[FallbackTarget]:
        """v2 §4.1 查找顺序：任务级 → 专用列表 → 通用 fallbacks → default_fallbacks。

        任务级 ``tasks.<name>.fallbacks`` 优先级最高：它表达的是"这个任务换到哪"，
        比全局的组间关系更具体。
        """
        out: list[FallbackTarget] = []
        if task is not None:
            task_cfg = self.tasks.get(task) or self.tasks.get("_default")
            for name in (task_cfg.fallbacks if task_cfg else None) or []:
                out.append(FallbackTarget(group=name))

        tables: list[dict[str, list[FallbackTarget]]] = []
        if kind == "context_window":
            tables.append(self.router.context_window_fallbacks)
        elif kind == "content_policy":
            tables.append(self.router.content_policy_fallbacks)
        tables.append(self.router.fallbacks)
        for table in tables:
            out.extend(table.get(group, []))
        out.extend(self.router.default_fallbacks)

        # 任务级与路由器可能指向同一组：去重但保留顺序
        seen: set[str] = set()
        unique: list[FallbackTarget] = []
        for t in out:
            if t.group in seen:
                continue
            seen.add(t.group)
            unique.append(t)
        return unique

    def task_timeout_s(self, task: str) -> float:
        """任务级超时覆盖；未配置则回退到 ``router.timeout_s``。"""
        task_cfg = self.tasks.get(task) or self.tasks.get("_default")
        if task_cfg is not None and task_cfg.timeout_s is not None:
            return float(task_cfg.timeout_s)
        return float(self.router.timeout_s)


# ---------- 校验（对应探针 validate_config.py 的 6 项检查）----------


def _fallback_target_group(item: Any) -> str:
    return FallbackTarget.coerce(item).group


def _validate_fallback_refs(
    cfg: LLMGWConfig, router_key: str, table: dict[str, list[FallbackTarget]], errors: list[str]
) -> None:
    groups = cfg.groups
    for src, targets in (table or {}).items():
        if src not in groups:
            errors.append(f"{router_key}: 源组 '{src}' 未在 groups 中定义")
        for t in targets or []:
            tgt = _fallback_target_group(t)
            if tgt not in groups:
                errors.append(f"{router_key}: 目标组 '{tgt}' 未在 groups 中定义")
            if tgt == src:
                errors.append(f"{router_key}: '{src}' 不能 fallback 到自己")


def _validate_price(cfg: LLMGWConfig, errors: list[str]) -> None:
    """v2 §6.5 第 1 条：input/output 必须 > 0，否则要显式 free: true。"""
    for gname, g in cfg.groups.items():
        for d in g.deployments:
            p = d.price_map()
            if not p["free"] and (float(p["input"] or 0) <= 0 or float(p["output"] or 0) <= 0):
                errors.append(
                    f"部署 '{d.id}'（组 {gname}）input/output 价格为 0 且未声明 free: true"
                )
            if float(p["input"] or 0) < 0 or float(p["output"] or 0) < 0:
                errors.append(f"部署 '{d.id}'（组 {gname}）价格不能为负")


def _validate_task_refs(cfg: LLMGWConfig, errors: list[str]) -> None:
    """tasks 里引用的组名必须存在（保守：缺组就报错，不猜）。"""
    groups = cfg.groups
    field_names = (
        "primary",
        "gate_model",
        "easy_model",
        "hard_model",
        "first",
        "escalate_to",
    )
    for tname, t in cfg.tasks.items():
        for f in field_names:
            val = getattr(t, f)
            if val is not None and val not in groups:
                errors.append(f"tasks.{tname}.{f}: 组 '{val}' 未在 groups 中定义")
        for fb in t.fallbacks or []:
            if fb not in groups:
                errors.append(f"tasks.{tname}.fallbacks: 组 '{fb}' 未在 groups 中定义")


def validate_dict(cfg: dict[str, Any]) -> list[str]:
    """纯 dict 校验入口（探针同款，保留供脚本/CLI 使用）。

    先过 pydantic 结构校验，再补跨字段规则。
    """
    try:
        model = _build_model(cfg)
    except Exception as e:  # noqa: BLE001 - pydantic/yaml 异常都要变成可读错误
        return [f"结构校验失败: {e}"]
    errors: list[str] = []

    # 1. id 全局唯一 + 必填
    all_ids = [d.id for d in model.all_deployments()]
    dupes = sorted({i for i in all_ids if all_ids.count(i) > 1})
    if dupes:
        errors.append(f"部署 id 重复: {dupes}")

    # 2. 三类 fallback 表 + default_fallbacks 引用的组都存在；不允许指向自己
    router = model.router
    _validate_fallback_refs(model, "fallbacks", router.fallbacks, errors)
    _validate_fallback_refs(
        model, "context_window_fallbacks", router.context_window_fallbacks, errors
    )
    _validate_fallback_refs(
        model, "content_policy_fallbacks", router.content_policy_fallbacks, errors
    )
    for t in router.default_fallbacks:
        tgt = _fallback_target_group(t)
        if tgt not in model.groups:
            errors.append(f"default_fallbacks: '{tgt}' 未在 groups 中定义")

    # 3. 价格校验（§6.5 第 1 条）
    _validate_price(model, errors)

    # 4. 数值约束
    if router.max_fallbacks < 0:
        errors.append("max_fallbacks 不能为负")
    if router.deadline_s <= router.timeout_s:
        errors.append(f"deadline_s({router.deadline_s}) 必须 > timeout_s({router.timeout_s})")
    if router.connect_timeout_s <= 0:
        errors.append(f"connect_timeout_s({router.connect_timeout_s}) 必须 > 0")
    elif router.connect_timeout_s >= router.timeout_s:
        errors.append(
            f"connect_timeout_s({router.connect_timeout_s}) 必须 < timeout_s({router.timeout_s})"
        )

    # 5. provider 必须存在
    for gname, g in model.groups.items():
        for d in g.deployments:
            if d.provider not in model.providers:
                errors.append(f"组 {gname} 部署 {d.id}: provider '{d.provider}' 未定义")

    # 6. tasks 引用的组必须存在
    _validate_task_refs(model, errors)

    # 7. 尚未实现的能力不能被"静默开启"：cache.enabled 会被拒绝（plan.md 阶段 B）
    if model.cache.enabled:
        errors.append(
            "cache.enabled=true 暂不支持：本地缓存尚未实现（plan.md 阶段 B），"
            "请设为 false，否则会以为开了缓存但实际每次都出网"
        )

    # 8. 任务级超时必须小于 deadline，否则 deadline 规则会被绕过
    for tname, t in model.tasks.items():
        if t.timeout_s is not None and t.timeout_s >= router.deadline_s:
            errors.append(
                f"tasks.{tname}.timeout_s({t.timeout_s}) 必须 < deadline_s({router.deadline_s})"
            )

    return errors


def _build_model(cfg: dict[str, Any]) -> LLMGWConfig:
    """把 dict 里的原始 fallback 目标项（str / dict）规整成 FallbackTarget 后再走 pydantic。"""
    coerced = dict(cfg)
    for table_key in ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks"):
        table = (coerced.get("router") or {}).get(table_key)
        if table:
            coerced.setdefault("router", {})[table_key] = {
                src: [FallbackTarget.coerce(t) for t in targets or []]
                for src, targets in table.items()
            }
    defaults = (coerced.get("router") or {}).get("default_fallbacks")
    if defaults:
        coerced.setdefault("router", {})["default_fallbacks"] = [
            FallbackTarget.coerce(t) for t in defaults
        ]
    return LLMGWConfig.model_validate(coerced)


def load_config(path: str | Path, *, check_env: bool = False) -> LLMGWConfig:
    """加载并校验配置；任何一项校验不过就抛 :class:`ConfigError`。

    ``check_env=True`` 时额外检查被引用 provider 的 ``api_key_env`` 已设置（fake 除外）。
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"找不到配置文件: {p}")
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigError([f"配置文件顶层必须是映射: {p.name}"])

    errors = validate_dict(raw)
    model = None
    if not errors:
        model = _build_model(raw)
        if check_env:
            errors.extend(_check_env(model))
    if errors:
        raise ConfigError(errors)
    assert model is not None
    return model


def _check_env(model: LLMGWConfig) -> list[str]:
    errors: list[str] = []
    for pdef in model.providers.values():
        if pdef.kind == "fake" or not pdef.api_key_env:
            continue
        if not os.environ.get(pdef.api_key_env):
            errors.append(f"provider '{pdef.kind}' 的 api_key_env '{pdef.api_key_env}' 未设置")
    return errors
