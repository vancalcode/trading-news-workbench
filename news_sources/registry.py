#!/usr/bin/env python3
"""新闻源注册表：按市场分组登记，pipeline 只遍历 enabled 源。

顺序稳定（A股源 → 加密源 → 占位源），输出与旧 SOURCES 列表完全一致。
"""
from news_sources.base import NewsSource
from news_sources import cn, crypto, fx, futures, us

SOURCES = [
    NewsSource("cn_wallstreetcn", "华尔街见闻", "cn", cn.fetch_wallstreetcn),
    NewsSource("cn_sina", "新浪7x24", "cn", cn.fetch_sina),
    NewsSource("cn_ths", "同花顺7x24", "cn", cn.fetch_ths),
    NewsSource("crypto_rss", "加密RSS(Cointelegraph+Decrypt)", "crypto", crypto.fetch_crypto),
    # 以下为扩展点：未接入前不参与抓取，避免空源污染 source_status
    NewsSource("us_placeholder", "美股新闻源", "us", us.fetch_us, enabled=False),
    NewsSource("fx_placeholder", "外汇新闻源", "fx", fx.fetch_fx, enabled=False),
    NewsSource("futures_placeholder", "期货新闻源", "futures", futures.fetch_futures, enabled=False),
]


def enabled_sources():
    return [s for s in SOURCES if s.enabled]


def by_market(market_id):
    return [s for s in SOURCES if s.market_id == market_id and s.enabled]


def labels():
    return {s.id: s.label for s in SOURCES}
