"""llmgw 数据结构（pydantic v2）。

依据：v1 §1.3 + v2 §2.4 / §6.3。
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict

Role = Literal["system", "user", "assistant"]
ResponseFormat = Literal["text", "json"]

FailureKind = Literal[
    "timeout",
    "rate_limit",
    "server",
    "auth",
    "bad_request",
    "not_found",
    "context_window",
    "content_policy",
    "unknown",
]

CostStatus = Literal["ok", "no_usage", "missing_price", "free_declared", "provider_reported"]


class Message(BaseModel):
    model_config = ConfigDict(frozen=True)

    role: Role
    content: str


class ChatRequest(BaseModel):
    task: str                            # 必填：任务名，路由与统计的主键
    messages: list[Message]
    temperature: float = 0.0
    max_tokens: int = 1024
    cache: bool | None = None           # None=按默认规则；True/False=强制
    response_format: ResponseFormat = "text"
    metadata: dict[str, str] = {}       # 业务标签，入库但不参与缓存键


class Usage(BaseModel):
    """归一化后的用量（v2 §6.3 契约）。

    - ``input_tokens``：【未命中缓存的、按正常输入价计费的】输入
    - ``cache_read_tokens``：命中缓存、按缓存读取价计费的输入
    - ``cache_write_tokens``：写缓存、按缓存写入价计费的输入（无此概念的厂商为 0）

    不变式：input_tokens + cache_read_tokens + cache_write_tokens == 本次请求的总输入 token。
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def total_input_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens


class FailureInfo(BaseModel):
    """一次失败的全部事实（v2 §2.4）。所有决策函数只读这三个字段 + 当前上下文。"""

    kind: FailureKind
    status: int | None = None
    retry_after_s: float | None = None


class Attempt(BaseModel):
    """一次真实发出的请求（v2 §2.4 取代 v1 的 Attempt）。"""

    hop: int                        # 第几跳 fallback，0 表示起始组
    group: str
    deployment_id: str
    retry_n: int                   # 本组内第几次尝试，从 0 开始
    ok: bool
    failure: FailureInfo | None = None
    wait_before_next_s: float = 0.0  # 失败后实际睡了多久（0 表示立刻换地方或未重试）
    latency_ms: int
    usage: Usage | None = None
    cost_usd: float = 0.0
    cost_status: CostStatus = "ok"


class ChatResponse(BaseModel):
    text: str
    model: str                      # 最终产出内容的部署的模型名
    usage: Usage
    cost_usd: float                 # 本次请求所有 attempt 的成本总和
    latency_ms: int                 # 端到端
    local_cache_hit: bool
    fallback_used: bool
    attempts: list[Attempt]
    fallback_depth: int = 0         # 第几跳 fallback（0 表示没跳组）
    route_reason: str               # 例如 "single:cheap" / "gate:hard->strong" / "cascade"
    final_group: str = ""
    final_deployment_id: str = ""


class Decision(BaseModel):
    """重试循环的决策输出（v2 §3.2）。"""

    action: Literal["retry", "fallback", "raise"]
    wait_s: float = 0.0


