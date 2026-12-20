#!/usr/bin/env python3
"""市场适配器基类。

每个市场（A股 / 加密货币 / 美股 / 未来的外汇 / 期货）实现一个适配器，
独立负责自己的：代码规范化、搜索、报价、K线、交易时段与相对强弱基准。
上层（watchlist / watchlist_view / history_store / kline / alerts）只依赖本接口，
不再写 ``if key.startswith("okx_")`` 这类跨市场分支。

新增市场步骤：
  1. 在 markets/ 下新建模块，继承 MarketAdapter，设置 id/label 等元信息；
  2. 实现 matches_key / normalize / fetch_quotes / fetch_kline；
  3. 按需实现 search / is_market_open / relative_basis / display_code；
  4. 在 markets/registry.py 的 _ADAPTERS 中登记（available=False 时可先占位）。
"""


class MarketAdapter:
    """单个市场的统一接口。所有方法都以规范化后的 key 为输入。"""

    id = ""                 # 英文短 id：cn / crypto / us / fx / futures
    label = ""              # 中文市场名：A股 / 加密货币 / 美股
    short_label = ""        # 卡片标签用短名
    icon = ""               # 前端展示用图标
    available = True        # False = 仅占位，不参与路由/搜索
    supports_short = False  # 是否允许做空（决定前端是否显示多/空切换）
    quote_max_age = 180     # 报价超过多少秒视为延迟
    quote_source = ""       # 报价来源说明
    kline_source = ""       # K线来源标识（写入本地库 source 字段）

    # ---------- 标识与规范化 ----------
    def matches_key(self, key):
        """该 key 是否属于本市场。"""
        return False

    def normalize(self, raw):
        """把用户输入解析为 (规范化 key, 错误信息)。失败时 key 为 None。"""
        raise NotImplementedError

    def display_code(self, key):
        """给通知/卡片用的简短代码展示。"""
        return key

    def validate_key(self, key):
        """校验 key 是否有效（如标的真实存在）。返回 (ok, message)。"""
        return bool(key), ""

    # ---------- 搜索 ----------
    def search(self, keyword, limit=10):
        """返回 [{key, instId, base, name, type, label, market, market_id}]。"""
        return []

    # ---------- 行情与 K 线 ----------
    def fetch_quotes(self, keys):
        """批量拉报价，返回 {key: quote}。"""
        raise NotImplementedError

    def fetch_kline(self, key, period, limit=120, cached=False):
        """拉指定周期 K 线，返回时间正序 bars [{day, open, high, low, close, volume}]。
        period: 1D / 60m / 15m / 5m。cached=True 允许走短 TTL 缓存（增量同步用）。
        """
        raise NotImplementedError

    # ---------- 交易时段 ----------
    def is_market_open(self, now=None):
        """当前是否处于可产生交易信号的时段。"""
        return True

    def session_reason(self, now=None):
        """休市原因（用于报价延迟说明）。"""
        return ""

    # ---------- 相对强弱 ----------
    def relative_basis(self, key, market_pct=0.0, btc_pct=0.0):
        """返回 (基准名称或 None, 基准涨跌幅)。None 表示该市场不做相对强弱。"""
        return None, 0.0

    # ---------- 元信息 ----------
    def stamp(self, quote):
        """给报价补上市场字段，避免上层反复判断来源。"""
        if isinstance(quote, dict):
            quote["market_id"] = self.id
            quote["market"] = self.label
            quote.setdefault("quote_source", self.quote_source)
        return quote

    def public_info(self):
        return {
            "id": self.id,
            "label": self.label,
            "short_label": self.short_label or self.label,
            "icon": self.icon,
            "available": bool(self.available),
            "supports_short": bool(self.supports_short),
            "quote_source": self.quote_source,
            "quote_max_age": self.quote_max_age,
        }
