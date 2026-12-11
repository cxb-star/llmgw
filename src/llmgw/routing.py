"""路由策略（plan.md 阶段 C / spec §5.2）。

三种策略：

- ``single``：固定一组，组内重试与 fallback（在 :mod:`llmgw.gateway` 里）。
- ``gate``：先用便宜模型判定难度，简单留便宜组，困难升级到强组。
- ``cascade``：便宜组先答，用校验器检查，不通过升级到强组。

本模块只负责"决定走哪一组 + 判定本身"，真正的重试 / fallback / 计价仍由
:class:`~llmgw.resilience.RetryRunner` 统一处理——网关是唯一的重试循环，
策略层不得自己再写一套。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from llmgw.config import ConfigError, TaskCfg
from llmgw.models import ChatRequest, Message

# --------------------------------------------------------------------------
# 校验器（cascade 用）
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Validation:
    ok: bool
    reason: str = ""


def _validate_json(text: str) -> Validation:
    """输出必须是合法 JSON。允许 ```json 包裹（模型常见习惯）。"""
    raw = text.strip()
    if raw.startswith("```"):
        # 去掉首行 ```json / ``` 与结尾的 ```
        lines = raw.splitlines()
        if lines:
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    if not raw:
        return Validation(False, "空输出")
    try:
        json.loads(raw)
    except json.JSONDecodeError as e:
        return Validation(False, f"JSON 解析失败: {e.msg} (pos {e.pos})")
    return Validation(True)


VALIDATORS: dict[str, object] = {
    "json_valid": _validate_json,
}


def validate_output(name: str | None, text: str) -> Validation:
    """按配置里的校验器名检查输出。未配置校验器视为不校验。"""
    if not name:
        return Validation(True)
    fn = VALIDATORS.get(name)
    if fn is None:
        raise ConfigError([f"未知的校验器 '{name}'，可用: {', '.join(sorted(VALIDATORS))}"])
    return fn(text)  # type: ignore[operator]


# --------------------------------------------------------------------------
# gate：难度判定
# --------------------------------------------------------------------------

DEFAULT_GATE_PROMPT = (
    "你是任务难度判定器。只输出一个词：easy 或 hard。\n"
    "easy = 简单、模式固定、无需推理；hard = 需要多步推理或专业知识。\n"
    "不要输出任何解释。"
)

_EASY_WORDS = re.compile(r"\beasy\b|简单|容易", re.IGNORECASE)
_HARD_WORDS = re.compile(r"\bhard\b|困难|复杂", re.IGNORECASE)


def parse_gate_verdict(text: str) -> bool:
    """把判定模型的输出翻译成"是否困难"。

    判定模型不听话时会输出解释文字；这里按"是否出现 hard 类词"做保守判断——
    拿不准就升级到强组，宁可多花钱也不能把难题交给便宜模型。
    """
    low = (text or "").strip().lower()
    if _HARD_WORDS.search(low):
        return True
    if _EASY_WORDS.search(low):
        return False
    return True  # 无法判定 → 当作 hard


def gate_prompt_for(task: TaskCfg, req: ChatRequest) -> list[Message]:
    """构造判定请求：只截取用户内容的前 ``gate_chars`` 个字符，控制判定成本。"""
    prompt = task.gate_prompt or DEFAULT_GATE_PROMPT
    user_text = "\n".join(m.content for m in req.messages if m.role == "user")
    snippet = user_text[: max(1, int(task.gate_chars))]
    return [
        Message(role="system", content=prompt),
        Message(role="user", content=snippet),
    ]


# --------------------------------------------------------------------------
# 策略解析
# --------------------------------------------------------------------------


@dataclass
class RoutePlan:
    """一次 chat 的路由计划：从哪开始、怎么升级、为什么。"""

    policy: str
    start_group: str
    upgrade_group: str | None = None
    gate_group: str | None = None
    validator: str | None = None
    notes: list[str] = field(default_factory=list)


def _require(task: TaskCfg, field_name: str, task_name: str) -> str:
    value = getattr(task, field_name, None)
    if not value:
        raise ConfigError([f"task '{task_name}'（{task.policy}）缺 {field_name}"])
    return value


def plan_for(task_name: str, task: TaskCfg) -> RoutePlan:
    """把任务配置翻译成执行计划；策略参数不齐时给出可定位的错误。"""
    if task.policy == "single":
        return RoutePlan(policy="single", start_group=_require(task, "primary", task_name))

    if task.policy == "gate":
        gate_group = _require(task, "gate_model", task_name)
        easy = _require(task, "easy_model", task_name)
        hard = _require(task, "hard_model", task_name)
        return RoutePlan(
            policy="gate",
            start_group=easy,
            upgrade_group=hard if hard != easy else None,
            gate_group=gate_group,
        )

    if task.policy == "cascade":
        first = _require(task, "first", task_name)
        escalate = _require(task, "escalate_to", task_name)
        return RoutePlan(
            policy="cascade",
            start_group=first,
            upgrade_group=escalate if escalate != first else None,
            validator=task.validator,
        )

    raise ConfigError([f"task '{task_name}' 的策略 '{task.policy}' 不支持"])
