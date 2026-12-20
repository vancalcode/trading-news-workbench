#!/usr/bin/env python3
"""加密货币新闻源：Cointelegraph 主源 + Decrypt 备源（公开 RSS，无需 API Key）。

与 A股源完全隔离；市场归属写 market_hint=["BTC"]，由 fetch_news.evaluate 过滤打分。
原 cryptocurrency.cv/api/bitcoin 已失效（404），2026-12 移除。
"""
import re
import sys
import urllib.request

from news_sources.common import UA, rss_time, dedup_key

CRYPTO_RSS = [
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("Decrypt", "https://decrypt.co/feed"),
]
CRYPTO_KW = re.compile(
    r"bitcoin|btc|ethereum|eth|crypto|etf|sec|binance|coinbase|blockchain|mining|halving|xrp|altcoin|stablecoin|defi",
    re.I)


def fetch_rss(name, url):
    """拉单个加密 RSS，返回统一格式消息列表；失败返回 []。"""
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=12) as r:
            raw = r.read().decode("utf-8", errors="ignore")
        import xml.etree.ElementTree as ET
        root = ET.fromstring(raw)
        out = []
        for i, it in enumerate(root.findall(".//item")):
            title = (it.findtext("title") or "").strip()
            if not title:
                continue
            desc = re.sub(r"<[^>]+>", "", it.findtext("description") or "").strip()[:300]
            blob = title + " " + desc
            if not CRYPTO_KW.search(blob):
                continue
            out.append({
                "id": f"crypto-{name[:2]}-{i}-{hash(title)%100000}",
                "title": title,
                "desc": desc,
                "source": name,
                "time": rss_time(it.findtext("pubDate")),
                "url": (it.findtext("link") or "").strip(),
                "tickers": ["BTC"] if re.search(r"bitcoin|btc", title, re.I)
                           else (["ETH"] if re.search(r"ethereum|eth", title, re.I) else []),
                "heat": 0,
                "type_hint": None,
                "market_hint": ["BTC"],
                "category": "",
            })
        return out
    except Exception as e:
        print(f"  [{name} RSS] 跳过: {type(e).__name__} {str(e)[:60]}", file=sys.stderr)
        return []


def fetch_crypto():
    """BTC/加密：双 RSS 源，按标题去重合并。"""
    out = []
    seen = set()
    for name, url in CRYPTO_RSS:
        for m in fetch_rss(name, url):
            k = dedup_key(m)
            if k and k in seen:
                continue
            seen.add(k)
            out.append(m)
    return out
