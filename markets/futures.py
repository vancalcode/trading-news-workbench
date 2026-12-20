#!/usr/bin/env python3
"""期货市场适配器占位。

后续接入商品/股指期货时，在这里实现：
  - matches_key: 例如 ``fut_RB2605`` / ``fut_IF2603``
  - normalize / search / fetch_quotes / fetch_kline
  - is_market_open: 按交易所/品种区分日盘与夜盘
  - relative_basis: 按品种设置基准或不做相对强弱
实现后把 available 改为 True 即可被上层自动发现，无需改动 watchlist 等模块。
"""
from markets.base import MarketAdapter


class FuturesMarket(MarketAdapter):
    id = "futures"
    label = "期货"
    short_label = "期货"
    icon = "📦"
    available = False
    supports_short = True
    quote_max_age = 120
    quote_source = "未接入"
    kline_source = "futures"

    def matches_key(self, key):
        return False

    def normalize(self, raw):
        return None, "期货市场尚未接入"

    def fetch_quotes(self, keys):
        return {}

    def fetch_kline(self, key, period, limit=120, cached=False):
        return []
