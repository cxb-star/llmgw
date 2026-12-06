"""用量归一化契约夹具测试（v2 §6.3，DeepSeek 实测夹具）。"""

import json
from pathlib import Path

from llmgw.providers.openai_compat import normalize_openai_usage

FIX = Path(__file__).parent / "fixtures" / "usage_deepseek.json"


def _load() -> dict:
    return json.loads(FIX.read_text(encoding="utf-8"))


def test_deepseek_no_cache() -> None:
    raw = _load()["no_cache"]
    u = normalize_openai_usage(raw)
    assert u.input_tokens == 1206
    assert u.cache_read_tokens == 0
    assert u.cache_write_tokens == 0
    assert u.output_tokens == 8
    assert u.total_input_tokens == 1206


def test_deepseek_partial_hit() -> None:
    raw = _load()["partial_hit"]
    u = normalize_openai_usage(raw)
    assert u.input_tokens == 182
    assert u.cache_read_tokens == 1024
    assert u.cache_write_tokens == 0
    assert u.output_tokens == 8
    assert u.total_input_tokens == 1206


def test_deepseek_long_context_no_cache() -> None:
    """2026-12-07 第二次实测（5206 token，冷缓存）。"""
    u = normalize_openai_usage(_load()["long_no_cache"])
    assert u.input_tokens == 5206
    assert u.cache_read_tokens == 0
    assert u.total_input_tokens == 5206


def test_deepseek_long_context_cached() -> None:
    """2026-12-07 实测：cached 4992 + miss 214 == prompt 5206，减法口径再次成立。"""
    u = normalize_openai_usage(_load()["long_cached"])
    assert u.input_tokens == 214
    assert u.cache_read_tokens == 4992
    assert u.total_input_tokens == 5206


def test_full_hit_boundary() -> None:
    """全命中（cache_read == prompt_tokens）时 input 应为 0，不变式仍成立。"""
    u = normalize_openai_usage(
        {
            "prompt_tokens": 1206,
            "completion_tokens": 8,
            "prompt_tokens_details": {"cached_tokens": 1206},
        }
    )
    assert u.input_tokens == 0
    assert u.cache_read_tokens == 1206
    assert u.total_input_tokens == 1206


def test_missing_usage_fields_default_zero() -> None:
    u = normalize_openai_usage({})
    assert u.input_tokens == 0
    assert u.output_tokens == 0
    assert u.cache_read_tokens == 0
