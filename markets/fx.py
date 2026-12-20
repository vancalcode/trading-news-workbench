#!/usr/bin/env python3
"""外汇市场适配器占位。

后续接入外汇行情时，在这里实现：
  - matches_key: 例如 ``fx_EURUSD`` / ``fx_USDJPY``
  - normalize / search / fetch_quotes / fetch_kline
  - is_market_open: 外汇 24×5 交易时段
  - relative_basis: 例如美元指数 DXY 作为基准
实现后把 available 改为 True 即可被上层自动发现，无需改动 watchlist 等模块。
"""
from markets.base import MarketAdapter


class FXMarket(MarketAdapter):
    id = "fx"
    label = "外汇"
    short_label = "外汇"
    icon = "💱"
    available = False
    supports_short = True
    quote_max_age = 120
    quote_source = "未接入"
    kline_source = "fx"

    def matches_key(self, key):
        return False

    def normalize(self, raw):
        return None, "外汇市场尚未接入"

    def fetch_quotes(self, keys):
        return {}

    def fetch_kline(self, key, period, limit=120, cached=False):
        return []
