"""市场模块：A股 / 加密货币 / 美股 / 外汇(占位) / 期货(占位)。

上层代码统一通过本包访问，不要直接写市场分支。
"""
from markets import registry
from markets.base import MarketAdapter
from markets.registry import (
    all_markets,
    display_code,
    for_key,
    get,
    label_of,
    list_public,
    market_id_of,
    normalize,
    search,
)

__all__ = [
    "MarketAdapter",
    "all_markets",
    "display_code",
    "for_key",
    "get",
    "label_of",
    "list_public",
    "market_id_of",
    "normalize",
    "registry",
    "search",
]
