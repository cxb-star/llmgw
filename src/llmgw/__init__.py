"""llmgw — LLM model gateway with routing, resilience, and cost tracking."""

from llmgw.config import ConfigError, LLMGWConfig, load_config
from llmgw.gateway import Gateway
from llmgw.models import (
    Attempt,
    ChatRequest,
    ChatResponse,
    Decision,
    FailureInfo,
    Message,
    Usage,
)
from llmgw.resilience import AllCooledDown, AllModelsFailed, DeadlineExceeded
from llmgw.store import Store

__version__ = "0.1.0"

__all__ = [
    "AllCooledDown",
    "AllModelsFailed",
    "Attempt",
    "ChatRequest",
    "ChatResponse",
    "ConfigError",
    "DeadlineExceeded",
    "Decision",
    "FailureInfo",
    "Gateway",
    "LLMGWConfig",
    "Message",
    "Store",
    "Usage",
    "load_config",
    "__version__",
]
