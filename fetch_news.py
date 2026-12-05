#!/usr/bin/env python3
"""
交易消息工作台 - 实时抓取管道（可每分钟轮询）

数据源（全部为公开 HTTP 接口，脚本可直接调用，无需 MCP/TOKEN）：
  1. 华尔街见闻 7x24 快讯  -> A股 + 全球宏观（带秒级时间戳、tags、score）
  2. 新浪财经 7x24 直播    -> A股快讯（带精确时间）
  3. Free Crypto News      -> BTC/加密（带来源、credibility）

流程：抓取 -> 规则过滤打分 -> 生成 news.json -> 工作台展示

用法：
  python3 fetch_news.py              # 单次抓取
  python3 fetch_news.py --loop       # 每60秒循环（按 filter_rules.json 的 refresh_seconds）
  python3 fetch_news.py --interval 60
"""
import json
import os
import re
import sys
import time
import html
import argparse
import urllib.request
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, "filter_rules.json"), "r", encoding="utf-8") as f:
    RULES = json.load(f)

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}


def fmt_time(raw):
    """把各源的时间统一成 'YYYY-MM-DD HH:MM:SS'；无法解析时原样返回"""
    if not raw:
        return ""
    s = str(raw).strip()
    # ISO: 2026-12-05T01:03:20Z / 2026-12-05T01:03:20+00:00
    m = re.match(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::(\d{2}))?", s)
    if m:
        return f"{m.group(1)} {m.group(2)}:{m.group(3) or '00'}"
    # 只有 HH:MM（无日期）——补今天，秒补00
    m = re.match(r"^(\d{1,2}:\d{2})(?::(\d{2}))?$", s)
    if m:
        return f"{datetime.now().strftime('%Y-%m-%d')} {m.group(1).zfill(5)}:{m.group(2) or '00'}"
    return s


def get_json(url, timeout=12):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------- 数据源适配器 ----------------

def fetch_wallstreetcn():
    """华尔街见闻 7x24 快讯：A股 + 全球宏观"""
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
    """新浪财经 7x24 直播：A股快讯"""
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


# 加密新闻源：Cointelegraph 主源 + Decrypt 备源（均为公开 RSS，无需 API Key）
# 原 cryptocurrency.cv/api/bitcoin 已失效（404），2026-12 移除。
CRYPTO_RSS = [
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("Decrypt", "https://decrypt.co/feed"),
]
CRYPTO_KW = re.compile(r"bitcoin|btc|ethereum|eth|crypto|etf|sec|binance|coinbase|blockchain|mining|halving|xrp|altcoin|stablecoin|defi", re.I)


def _rss_time(s):
    """RFC2822 (Sat, 05 Dec 2026 07:46:00 +0000) -> 'YYYY-MM-DD HH:MM:SS'。"""
    if not s:
        return ""
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(s)
        if dt:
            return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        pass
    return fmt_time(s)


def _fetch_crypto_rss(name, url):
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
                "time": _rss_time(it.findtext("pubDate")),
                "url": (it.findtext("link") or "").strip(),
                "tickers": ["BTC"] if re.search(r"bitcoin|btc", title, re.I) else (["ETH"] if re.search(r"ethereum|eth", title, re.I) else []),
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
    """BTC/加密：Cointelegraph + Decrypt 双 RSS 源，去重合并。"""
    out = []
    seen = set()
    for name, url in CRYPTO_RSS:
        for m in _fetch_crypto_rss(name, url):
            k = dedup_key(m)
            if k and k in seen:
                continue
            seen.add(k)
            out.append(m)
    return out


SOURCES = [fetch_wallstreetcn, fetch_sina, fetch_crypto]


# ---------------- 过滤引擎（与 filter_rules.json 对齐） ----------------

def hit(text, words):
    """匹配词表：含正则元字符(如 .{0,6})按正则，否则按普通子串"""
    t = (text or "")
    matched = []
    for w in words:
        w = str(w)
        if any(c in w for c in (".", "{", "}", "|", "*", "+", "?", "[", "]", "(", ")")):
            import re as _re
            if _re.search(w, t):
                matched.append(w)
        elif w.lower() in t.lower():
            matched.append(w)
    return matched


def dedup_key(msg):
    """去重键：标题去掉【】包裹与标点后取前18字归一（同一事件多条快讯能合并）"""
    t = msg.get("title", "")
    t = re.sub(r"^【(.+?)】", r"\1", t)  # 去掉外层【】，保留内容
    t = re.sub(r"[\s，。！？、：""''（）()【】·—-]", "", t)
    return t[:18]


def evaluate(msg):
    text = msg.get("title", "") + " " + msg.get("desc", "")
    title = msg.get("title", "")

    if hit(text, RULES["exclude_keywords"]):
        return None, "命中排除词"

    src_w = RULES["source_weights"].get(msg.get("source", "未知来源"), 1)

    # 市场归属
    markets = set(msg.get("market_hint") or [])
    weak = 0
    for mk, groups in RULES["markets"].items():
        for words in groups["keywords"].values():
            h = hit(text, words)
            if h:
                markets.add(mk)
                weak += len(h)
    markets = [m for m in markets if m in RULES["markets"]]

    # 强信号：标题命中
    strong = []
    for key, words in RULES["strong_signals"].items():
        if key == "description":
            continue
        strong += hit(title, words)

    # 热度：Crypto News 的 credibility 已转成 0-100；华尔街见闻 score 只做小加分
    heat = float(msg.get("heat", 0) or 0)
    wscn_score = float(msg.get("wscn_score", 0) or 0)
    if heat >= 20:
        strong.append(f"热度{int(heat)}")

    is_crypto = "BTC" in (msg.get("market_hint") or []) and msg.get("source") not in ("华尔街见闻", "新浪7x24")

    if not strong and weak < RULES["thresholds"]["weak_min_hits"] and not is_crypto:
        return None, "未达入选阈值"

    # 弱命中1个词时，必须来自强来源(权重>=3)或有动作词，避免噪音（加密源豁免）
    if not strong and weak == 1 and src_w < 3 and not is_crypto:
        if not hit(text, RULES["scoring"]["action_words"]):
            return None, "单词弱命中且非强来源"

    score = 0
    if strong:
        score += RULES["scoring"]["weights"]["strong_signal"]
    score += min(weak, 3) * RULES["scoring"]["weights"]["weak_keyword"]
    score += RULES["scoring"]["weights"]["source_weight_3"] if src_w >= 3 else (
        RULES["scoring"]["weights"]["source_weight_2"] if src_w == 2 else 0)
    if len(markets) >= 2:
        score += RULES["scoring"]["weights"]["multi_market"]
    if hit(text, RULES["scoring"]["action_words"]):
        score += RULES["scoring"]["weights"]["action_word"]
    if heat >= 20:
        score += min(int(heat / 10), 3)
    if wscn_score >= 2:
        score += 1
    if is_crypto:
        score += 3   # 加密源已做主题过滤，给基础分避免全被挡

    if score < RULES["thresholds"]["min_score"]:
        return None, "得分不足"

    level = "S" if score >= 7 else ("A" if score >= 4 else "B")
    if level not in RULES["thresholds"]["keep_levels"]:
        return None, "等级低于保留线"

    # 市场不明时归全球宏观
    if not markets:
        markets = ["全球宏观"]

    up = bool(hit(text, RULES["direction_rules"]["bullish"]))
    down = bool(hit(text, RULES["direction_rules"]["bearish"]))
    dirs = [{"m": m, "d": "down" if down else ("up" if up else "flat")} for m in markets]

    # 类型判定
    type_ = msg.get("type_hint")
    if not type_:
        for mk, groups in RULES["markets"].items():
            for tp, words in groups["keywords"].items():
                if hit(text, words):
                    type_ = tp
                    break
            if type_:
                break
    type_ = type_ or "综合"

    out = dict(msg)
    out.update({
        "level": level, "score": score, "markets": markets,
        "type": type_, "dirs": dirs, "badges": markets,
        "heat": round(heat, 1),
    })
    return out, None


def run(verbose=True, do_score=True, write=True):
    raw = []
    src_names = []
    source_status = {}   # 每个数据源的抓取成败，供前端区分"没消息"和"源挂了"
    for fn in SOURCES:
        label = {"fetch_wallstreetcn": "华尔街见闻", "fetch_sina": "新浪7x24", "fetch_crypto": "加密RSS(Cointelegraph+Decrypt)"}.get(fn.__name__, fn.__name__)
        try:
            got = fn()
        except Exception as e:
            got = []
            print(f"  [{label}] 异常: {type(e).__name__} {e}", file=sys.stderr)
        raw += got
        source_status[label] = {"ok": bool(got), "count": len(got)}
        if got:
            src_names.append(label)
        if verbose:
            print(f"  [{fn.__name__}] {len(got)} 条")

    # 去重
    seen = set()
    deduped = []
    for m in raw:
        k = dedup_key(m)
        if k and k in seen:
            continue
        seen.add(k)
        deduped.append(m)

    kept = []
    for m in deduped:
        r, why = evaluate(m)
        if r:
            kept.append(r)
        elif verbose:
            print(f"    丢弃[{why}] {m['title'][:36]}")

    # 排序：热度优先，其次时间
    # 按发布时间倒序（最新在前）；完整日期+时分秒的字符串字典序即时间序
    kept.sort(key=lambda x: x.get("time", ""), reverse=True)

    # 保留上一轮的流动性评分与刷新提示（评分每12小时算一次，抓取更频繁）
    old_liquidity = None
    old_refresh_info = None
    try:
        with open(os.path.join(BASE, "news.json"), "r", encoding="utf-8") as f:
            prev = json.load(f)
            old_liquidity = prev.get("liquidity")
            old_refresh_info = prev.get("refresh_info")
    except Exception:
        pass

    payload = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "+".join(src_names) if src_names else "无源",
        "scanned": len(raw),
        "kept": len(kept),
        "dropped": len(deduped) - len(kept),
        "dedup_removed": len(raw) - len(deduped),
        "messages": kept,
        "liquidity": old_liquidity,       # 保留评分，跳过小时不改它
        "refresh_info": old_refresh_info, # 保留最近刷新提示（手动/自动时间戳）
        "source_status": source_status,   # 各源成败：{源名: {ok, count}}
    }
    # 原子写入：先写临时文件再重命名，避免工作台读到写了一半的文件
    # write=False 时只返回数据不落盘（供盯盘消息追查用，避免覆盖工作台数据）
    if write:
        out_path = os.path.join(BASE, "news.json")
        tmp_path = out_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, out_path)

    # 流动性评分由 server.py 统一调度（每12小时定时 + 手动刷新）。
    # 独立脚本运行时若显式要评分，用 do_score=True。
    if do_score:
        try:
            import liquidity_score
            liquidity_score.main()
        except Exception as e:
            print(f"  [流动性评分] 跳过: {type(e).__name__} {str(e)[:60]}")

    if verbose:
        print(f"\n扫描 {len(raw)} -> 去重 {len(deduped)} -> 保留 {len(kept)} -> 丢弃 {len(deduped)-len(kept)}")
        for m in kept[:12]:
            print(f"  {m['level']} score={m['score']:<3} heat={m.get('heat',0):<6} {str(m['markets']):<20} {m['title'][:40]}")
    return payload


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--interval", type=int, default=RULES["thresholds"]["refresh_seconds"])
    args = ap.parse_args()

    if args.loop:
        print(f"启动循环，每 {args.interval} 秒抓取一次（Ctrl+C 停止）")
        print("工作台：用浏览器打开 消息工作台.html，或在 /workspace 起 http.server 后访问")
        while True:
            try:
                run()
            except Exception as e:
                print(f"本轮失败: {type(e).__name__} {e}")
            time.sleep(args.interval)
    else:
        run()
