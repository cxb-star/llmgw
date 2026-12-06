"""provider 工厂：按配置建实例、只在需要时读 key。"""

import pytest

from llmgw.config import ConfigError, DeploymentCfg, GroupCfg, LLMGWConfig, ProviderCfg
from llmgw.providers.anthropic import AnthropicProvider
from llmgw.providers.factory import build_providers, used_providers
from llmgw.providers.fake import FakeProvider
from llmgw.providers.openai_compat import OpenAICompatProvider


def _cfg(**providers) -> LLMGWConfig:
    return LLMGWConfig(
        providers=providers,
        groups={
            "g": GroupCfg(
                deployments=[DeploymentCfg(id="d1", provider="pa", model="m")]
            )
        },
    )


def test_builds_each_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PA_KEY", "k1")
    monkeypatch.setenv("PB_KEY", "k2")
    cfg = _cfg(
        pa=ProviderCfg(kind="openai_compat", base_url="https://x.invalid/v1", api_key_env="PA_KEY"),
        pb=ProviderCfg(kind="anthropic", api_key_env="PB_KEY"),
        pf=ProviderCfg(kind="fake"),
    )
    got = build_providers(cfg)
    assert isinstance(got["pa"], OpenAICompatProvider)
    assert isinstance(got["pb"], AnthropicProvider)
    assert isinstance(got["pf"], FakeProvider)
    assert got["pa"].api_key == "k1"
    assert got["pb"].api_key == "k2"


def test_missing_key_raises_readable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NOPE_KEY", raising=False)
    cfg = _cfg(pa=ProviderCfg(kind="anthropic", api_key_env="NOPE_KEY"))
    with pytest.raises(ConfigError) as ei:
        build_providers(cfg)
    assert any("NOPE_KEY" in e for e in ei.value.errors)


def test_only_filters_so_unused_providers_need_no_key(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("UNUSED_KEY", raising=False)
    monkeypatch.setenv("USED_KEY", "x")
    cfg = _cfg(
        used=ProviderCfg(kind="anthropic", api_key_env="USED_KEY"),
        unused=ProviderCfg(kind="anthropic", api_key_env="UNUSED_KEY"),
    )
    got = build_providers(cfg, only={"used"})
    assert set(got) == {"used"}


def test_unknown_kind_rejected() -> None:
    cfg = _cfg(pa=ProviderCfg(kind="mystery"))
    with pytest.raises(ConfigError) as ei:
        build_providers(cfg)
    assert any("不支持" in e for e in ei.value.errors)


def test_openai_compat_requires_base_url() -> None:
    cfg = _cfg(pa=ProviderCfg(kind="openai_compat", api_key_env=None))
    with pytest.raises(ConfigError) as ei:
        build_providers(cfg)
    assert any("base_url" in e for e in ei.value.errors)


def test_used_providers() -> None:
    cfg = _cfg(pa=ProviderCfg(kind="fake"))
    assert used_providers(cfg) == {"pa"}