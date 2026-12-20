#!/usr/bin/env python3
"""A股新闻源：华尔街见闻快讯 / 新浪7x24 / 同花顺7x24。

只处理 A股与全球宏观快讯；加密源在 crypto.py，美股源在 us.py。
新增国内源只需在本文件加 fetch_xxx()，再到 registry.py 登记。
"""
import re
import sys
import json
import html
import urllib.request
from datetime import datetime

from news_sources.common import UA, fmt_time, get_json


def fetch_wallstreetcn():
    """华尔街见闻 7x24 快讯：A股 + 全球宏观。"""
    url = "https://api-one-wscn.awtmt.com/apiv1/content/lives?channel=global-channel&client=pc&limit=30"
    try:
        d = get_json(url)
        items = d.get("data", {}).get("items", [])
        out = []
        for it in items:
            title = (it.get("title") or "").strip()
            text = (it.get("content_text") or "").strip()
            if not title and not text:
                continue
            ts = it.get("display_time")
            tstr = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else ""
            out.append({
                "id": f"wscn-{it.get('id')}",
                "title": title or text[:50],
                "desc": text,
                "source": "华尔街见闻",
                "time": tstr,
                "ts": float(ts) if ts else 0,
                "url": f"https://wallstreetcn.com/live/{it.get('id')}" if it.get("id") else "",
                "tickers": [s for s in (it.get("symbols") or []) if isinstance(s, str)][:5],
                "heat": 0,
                "wscn_score": float(it.get("score") or 0),
                "type_hint": None,
                "market_hint": None,
            })
        return out
    except Exception as e:
        print(f"  [华尔街见闻] 跳过: {type(e).__name__} {str(e)[:60]}", file=sys.stderr)
        return []


def fetch_sina():
    """新浪财经 7x24 直播：A股快讯。"""
    url = "https://zhibo.sina.com.cn/api/zhibo/feed?page=1&page_size=30&zhibo_id=152&tag_id=0&dire=f&dpc=1"
    try:
        d = get_json(url)
        lst = d.get("result", {}).get("data", {}).get("feed", {}).get("list", [])
        out = []
        for it in lst:
            text = html.unescape(re.sub(r"<[^>]+>", "", it.get("rich_text") or "")).strip()
            if not text:
                continue
            ct = it.get("create_time") or ""
            out.append({
                "id": f"sina-{it.get('id')}",
                "title": text[:60],
                "desc": text,
                "source": "新浪7x24",
                "time": fmt_time(ct),
                "url": it.get("docurl") or "",
                "tickers": [],
                "heat": 0,
                "type_hint": None,
                "market_hint": None,
            })
        return out
    except Exception as e:
        print(f"  [新浪7x24] 跳过: {type(e).__name__} {str(e)[:60]}", file=sys.stderr)
        return []


def fetch_ths():
    """同花顺 7x24：A股行业/公司快讯（带行业概念标签与关联个股）。"""
    url = "https://news.10jqka.com.cn/tapp/news/push/stock/?page=1&tag=&track=website&pagesize=100"
    try:
        # 同花顺不走系统代理（本机代理会被站点拒绝）
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(url, headers={
            "User-Agent": UA["User-Agent"], "Referer": "https://www.10jqka.com.cn/"})
        with opener.open(req, timeout=12) as r:
            d = json.loads(r.read().decode("utf-8", errors="ignore"))
        out = []
        for it in ((d.get("data") or {}).get("list") or []):
            tags = [str(t.get("name")) for t in (it.get("tags") or []) if isinstance(t, dict)]
            if "A股" not in tags:
                continue
            fields = [str(f.get("name")) for f in (it.get("field") or []) if isinstance(f, dict) and f.get("name")]
            if "公告" in tags and not fields:
                continue
            title = str(it.get("title") or "").strip()
            if not title:
                continue
            ts = int(it.get("ctime") or 0)
            stocks = [str(s.get("name")) for s in (it.get("stock") or []) if isinstance(s, dict) and s.get("name")]
            out.append({
                "id": f"ths-{it.get('id')}",
                "title": title[:80],
                "desc": str(it.get("digest") or title)[:200],
                "source": "同花顺7x24",
                "time": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else "",
                "ts": float(ts),
                "url": str(it.get("url") or ""),
                "tickers": stocks[:3],
                "fields": fields[:4],
                "heat": 0,
                "type_hint": None,
                "market_hint": ["A股"],
            })
        return out
    except Exception as e:
        print(f"  [同花顺7x24] 跳过: {type(e).__name__} {str(e)[:60]}", file=sys.stderr)
        return []
