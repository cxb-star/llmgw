"""providers 包：厂商适配器（错误分类 + usage 归一化 + 调用）。"""

from llmgw.providers.base import Provider, ProviderError, ProviderResult
from llmgw.providers.fake import FakeProvider

__all__ = ["Provider", "ProviderError", "ProviderResult", "FakeProvider"]
