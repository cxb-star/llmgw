"""成本计算测试（v2 §6.4 对照向量 + 换算 + cost_status）。"""

import pytest

from llmgw.models import Usage
from llmgw.pricing import compute_cost, per_token_from_million, price_per_token


def test_price_per_token_conversion() -> None:
    assert price_per_token(3.0) == 3e-6
    assert price_per_token(1_000_000) == 1.0
    # 换算错误测试：input 3.0/百万 → 3e-06，用它算 1M token 得 3.0
    price = per_token_from_million({"input": 3.0, "output": 0.0})
    assert price["input"] == 3e-6
    assert compute_cost(Usage(input_tokens=1_000_000), price)[0] == pytest.approx(3.0)


def test_cost_vector_0_185() -> None:
    """§6.4 对照向量：总输入 112000（缓存读 100000）、输出 800 → 0.185 USD。"""
    price = per_token_from_million(
        {"input": 10.0, "output": 50.0, "cache_read": 0.25, "cache_write": None}
    )
    usage = Usage(input_tokens=12_000, cache_read_tokens=100_000, output_tokens=800)
    cost, status = compute_cost(usage, price)
    assert cost == pytest.approx(0.185, abs=1e-9)
    assert status == "ok"


def test_no_usage() -> None:
    cost, status = compute_cost(None, {})
    assert cost == 0.0
    assert status == "no_usage"


def test_missing_price() -> None:
    price = per_token_from_million({"input": 10.0, "output": 50.0, "cache_read": None})
    usage = Usage(input_tokens=10, output_tokens=1, cache_read_tokens=5)
    cost, status = compute_cost(usage, price)
    assert cost == 0.0
    assert status == "missing_price"


def test_free_declared() -> None:
    price = per_token_from_million({"input": 0.0, "output": 0.0, "free": True})
    usage = Usage(input_tokens=10, output_tokens=1)
    cost, status = compute_cost(usage, price)
    assert cost == 0.0
    assert status == "free_declared"


def test_cache_write_priced() -> None:
    price = per_token_from_million(
        {"input": 10.0, "output": 50.0, "cache_read": 0.25, "cache_write": 1.25}
    )
    usage = Usage(input_tokens=1000, cache_write_tokens=200, output_tokens=10)
    cost, status = compute_cost(usage, price)
    expected = 1000 * 10 / 1e6 + 200 * 1.25 / 1e6 + 10 * 50 / 1e6
    assert cost == pytest.approx(expected)
    assert status == "ok"
