"""按配置构建 provider 实例；密钥只从环境变量读取。"""

from __future__ import annotations

import os

from llmgw.config import ConfigError, LLMGWConfig, ProviderCfg
from llmgw.env import load_dotenv
from llmgw.providers.anthropic import AnthropicProvider
from llmgw.providers.base import Provider
from llmgw.providers.fake import FakeProvider
from llmgw.providers.openai_compat import OpenAICompatProvider


def _api_key(pdef: ProviderCfg, name: str) -> str | None:
    """从 ``api_key_env`` 指定的环境变量取 key；未配置变量名时返回 None（由网关报错）。"""
    if not pdef.api_key_env:
        return None
    key = os.environ.get(pdef.api_key_env)
    if not key:
        # 本地开发便利：允许项目根目录的 .env 提供（已 gitignore）
        load_dotenv()
        key = os.environ.get(pdef.api_key_env)
    if not key:
        raise ConfigError([f"provider '{name}' 的环境变量 {pdef.api_key_env} 未设置"])
    return key


def build_providers(
    config: LLMGWConfig, *, only: set[str] | None = None
) -> dict[str, Provider]:
    """为配置里的每个 provider 建实例。

    ``only`` 给定时只构建这些名字（v1 §1.4：只对被用到的 provider 报 key 缺失）。
    fake 不需要 key。
    """
    out: dict[str, Provider] = {}
    for name, pdef in config.providers.items():
        if only is not None and name not in only:
            continue
        if pdef.kind == "fake":
            out[name] = FakeProvider()
        elif pdef.kind == "openai_compat":
            if not pdef.base_url:
                raise ConfigError([f"provider '{name}'（openai_compat）缺 base_url"])
            out[name] = OpenAICompatProvider(
                base_url=pdef.base_url, api_key=_api_key(pdef, name)
            )
        elif pdef.kind == "anthropic":
            out[name] = AnthropicProvider(api_key=_api_key(pdef, name))
        else:
            raise ConfigError([f"provider '{name}' 的 kind '{pdef.kind}' 不支持"])
    return out


def used_providers(config: LLMGWConfig) -> set[str]:
    """配置里被任何部署引用到的 provider 名字。"""
    return {d.provider for d in config.all_deployments()}