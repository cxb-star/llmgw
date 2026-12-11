"""成本计算（v2 §6.4）。"""

from __future__ import annotations

from llmgw.models import Usage


def price_per_token(p_per_million: float) -> float:
    """配置里是「美元/每百万 token」，换算为「每 token」。"""
    return p_per_million / 1_000_000


def per_token_from_million(price_map: dict) -> dict:
    """把配置的「每百万 token」价格 map 换成「每 token」价格 dict。

    ``cache_read`` / ``cache_write`` 为 None 表示未配置该项单价（供 compute_cost
    判 missing_price）；其余为每 token 价格。
    """
    out: dict = {"free": bool(price_map.get("free", False))}
    for key in ("input", "output", "cache_read", "cache_write"):
        v = price_map.get(key)
        out[key] = None if v is None else price_per_token(float(v))
    return out


def compute_cost(
    usage: Usage | None,
    price: dict,
    provider_cost: float | None = None,
) -> tuple[float, str]:
    """返回 (成本USD, cost_status)。

    ``price`` 是【每 token】单价 dict，键：input/output/cache_read/cache_write/free。
    其中 input/output 必须存在（配置校验保证），cache_read/cache_write 可为 None。

    厂商自报成本（``provider_cost``）优先：它通常比"按配置单价估算"更准，且能覆盖
    配置里没写的缓存档位。此时 ``cost_status=provider_reported``，账面上能看出来
    这一笔不是按我们的价目表算的。
    """
    if usage is None:
        return 0.0, "no_usage"
    if provider_cost is not None:
        return float(provider_cost), "provider_reported"
    needs = [
        ("input", usage.input_tokens),
        ("output", usage.output_tokens),
        ("cache_read", usage.cache_read_tokens),
        ("cache_write", usage.cache_write_tokens),
    ]
    for name, tokens in needs:
        if tokens > 0 and price.get(name) is None:
            return 0.0, "missing_price"
    cost = (
        usage.input_tokens * price["input"]
        + usage.output_tokens * price["output"]
        + usage.cache_read_tokens * (price.get("cache_read") or 0.0)
        + usage.cache_write_tokens * (price.get("cache_write") or 0.0)
    )
    return cost, ("free_declared" if price.get("free") else "ok")
