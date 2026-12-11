"""提示词构造与前缀缓存（plan.md 阶段 B / spec §5.6）。

厂商的前缀缓存（Anthropic / DeepSeek 等）按**前缀**匹配：只有从头开始完全一致
的部分才可能命中。所以固定内容（系统提示、画像、规则）必须排在最前面，可变内容
（用户这一句、日期、ID）只能排在其后。

``build_messages`` 就按这个顺序拼装；``check_prefix_pollution`` 在加载配置/构造请求
时报警，用处是抓住"把日期、用户名、UUID 混进系统提示"这类会让命中率恒为 0 的错误。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from llmgw.models import ChatRequest, Message

# 看起来像"每次请求都变"的内容：出现即视为前缀污染
_VOLATILE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ISO 日期/时间", re.compile(r"\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2})?)?")),
    ("UUID", re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-", re.IGNORECASE)),
    ("长十六进制串", re.compile(r"\b[0-9a-f]{24,}\b", re.IGNORECASE)),
    ("时间戳", re.compile(r"\b1[6-9]\d{8}\b|\b2\d{9}\b")),
    (
        "当前时间措辞",
        re.compile(r"(当前时间|现在时间|今天是|current time|today is)", re.IGNORECASE),
    ),
)


@dataclass(frozen=True)
class PrefixWarning:
    """一处前缀污染。``index`` 是 Message 在列表中的位置，便于定位。"""

    index: int
    reason: str
    snippet: str


@dataclass
class BuiltPrompt:
    """拼装结果。``fixed_count`` 表示前 N 条是固定前缀。"""

    messages: list[Message]
    fixed_count: int = 0
    warnings: list[PrefixWarning] = field(default_factory=list)

    @property
    def prefix(self) -> list[Message]:
        return self.messages[: self.fixed_count]

    @property
    def suffix(self) -> list[Message]:
        return self.messages[self.fixed_count :]


def _scan(text: str) -> list[str]:
    hits: list[str] = []
    for label, pattern in _VOLATILE_PATTERNS:
        if pattern.search(text):
            hits.append(label)
    return hits


def check_prefix_pollution(messages: list[Message]) -> list[PrefixWarning]:
    """扫描请求里的**固定段**（system 消息）是否混入了易变内容。

    只看 system：user/assistant 内容天然可变，不应报警。
    """
    warnings: list[PrefixWarning] = []
    for i, m in enumerate(messages):
        if m.role != "system":
            continue
        hits = _scan(m.content)
        if hits:
            warnings.append(
                PrefixWarning(
                    index=i,
                    reason="system 消息含易变内容：" + "、".join(hits),
                    snippet=m.content[:80],
                )
            )
    return warnings


def build_messages(
    fixed: list[Message] | None = None,
    user: str | list[Message] | None = None,
) -> BuiltPrompt:
    """固定前缀在前、可变内容在后。

    固定段只能是 system 或 assistant（画像、示例）；若传进来的固定段里混了 user
    消息，会被移到后面——user 消息不可能出现在前缀里。
    """
    fixed = list(fixed or [])
    head = [m for m in fixed if m.role != "user"]
    tail: list[Message] = [m for m in fixed if m.role == "user"]

    if isinstance(user, str):
        if user:
            tail.append(Message(role="user", content=user))
    elif user:
        tail.extend(user)

    warnings = check_prefix_pollution(head)
    return BuiltPrompt(messages=head + tail, fixed_count=len(head), warnings=warnings)


def rebuild_for_request(req: ChatRequest, fixed: list[Message] | None = None) -> BuiltPrompt:
    """在已有请求上重排：把 system 提到前面，其余保持原顺序。"""
    systems = [m for m in req.messages if m.role == "system"]
    others = [m for m in req.messages if m.role != "system"]
    prefix = list(fixed or []) + systems
    warnings = check_prefix_pollution(prefix)
    return BuiltPrompt(
        messages=prefix + others,
        fixed_count=len(prefix),
        warnings=warnings,
    )
