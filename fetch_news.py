#!/usr/bin/env python3
"""
交易消息工作台 - 实时抓取管道（服务端每 5 分钟一轮）

数据源按市场拆分在 news_sources/（全部为公开 HTTP 接口，无需 MCP/TOKEN）：
  · cn.py    华尔街见闻 / 新浪7x24 / 同花顺7x24  -> A股 + 全球宏观
  · crypto.py  Cointelegraph + Decrypt RSS       -> BTC/加密
  · us.py / fx.py / futures.py                   -> 扩展占位，尚未接入

本文件只保留：抓取调度 -> 去重 -> 规则过滤打分 -> 生成 news.json。

用法：
  python3 fetch_news.py              # 单次抓取（含流动性评分）
  python3 fetch_news.py --loop       # 独立循环（默认 300 秒，与 server 同跑会被拒绝）

公共入口：get_news(force=False, ...) —— 单飞锁 + TTL 缓存 + 统一落盘，
其他模块（盯盘追查消息等）直接调用它，不再各自抓取上游。
"""
import json
import os
import re
import sys
import time
import html
import argparse
import threading
import urllib.request
from datetime import datetime

import runlog

BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, "filter_rules.json"), "r", encoding="utf-8") as f:
    RULES = json.load(f)

# 数据源已按市场拆分到 news_sources/：A股 / 加密 / 美股 / 外汇 / 期货。
# 以下别名保留旧接口，供现有脚本或测试直接 import fetch_news.fetch_xxx。
from news_sources import cn, crypto
from news_sources.common import UA, fmt_time, get_json, rss_time, dedup_key
from news_sources.registry import SOURCES, enabled_sources, by_market

_rss_time = rss_time
_fetch_crypto_rss = crypto.fetch_rss
fetch_wallstreetcn = cn.fetch_wallstreetcn
fetch_sina = cn.fetch_sina
fetch_ths = cn.fetch_ths
fetch_crypto = crypto.fetch_crypto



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


NEWS_PATH = os.path.join(BASE, "news.json")
NEWS_TTL = max(60, int((RULES.get("thresholds") or {}).get("refresh_seconds", 300)))
_refresh_lock = threading.Lock()
_cache = {"ts": 0.0, "payload": None, "mtime": 0.0}


def _read_disk_news():
    try:
        with open(NEWS_PATH, encoding="utf-8") as f:
            payload = json.load(f)
        return payload, os.path.getmtime(NEWS_PATH)
    except Exception:
        return None, 0.0


def _payload_age(payload, mtime):
    """消息快照年龄（秒）：优先用 updated_at，缺失时退回文件 mtime。"""
    try:
        dt = datetime.strptime(str(payload.get("updated_at") or ""), "%Y-%m-%d %H:%M:%S")
        return max(0.0, (datetime.now() - dt).total_seconds())
    except Exception:
        return (time.time() - mtime) if mtime else 1e9


def _fetch_payload(verbose=False, write=True, trigger="auto"):
    """真正执行一轮抓取→去重→过滤打分→构造 payload（不做评分/不加锁）。"""
    raw = []
    src_names = []
    source_status = {}   # 每个数据源的抓取成败，供前端区分"没消息"和"源挂了"
    for src in enabled_sources():
        label = src.label
        err = ""
        try:
            got = src.fetch()
        except Exception as e:
            got = []
            err = f"{type(e).__name__}: {str(e)[:80]}"
            print(f"  [{label}] 异常: {type(e).__name__} {e}", file=sys.stderr)
            runlog.log_event("news", "source_fetch", event="error", status="error",
                             trigger=trigger, input={"source": src.id, "label": label},
                             error=err)
        raw += got
        source_status[label] = {"ok": bool(got), "count": len(got)}
        if err:
            source_status[label]["error"] = err
        if got:
            src_names.append(label)
        if verbose:
            print(f"  [{src.id}] {len(got)} 条")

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

    # 排序：按发布时间倒序（最新在前）
    kept.sort(key=lambda x: x.get("time", ""), reverse=True)

    # 保留上一轮的流动性评分与刷新提示（评分由手动刷新触发，消息流不覆盖它）
    old_liquidity = None
    old_refresh_info = None
    prev = _cache.get("payload")
    if not prev:
        prev, _ = _read_disk_news()
    if prev:
        old_liquidity = prev.get("liquidity")
        old_refresh_info = prev.get("refresh_info")

    payload = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "+".join(src_names) if src_names else "无源",
        "scanned": len(raw),
        "kept": len(kept),
        "dropped": len(deduped) - len(kept),
        "dedup_removed": len(raw) - len(deduped),
        "messages": kept,
        "liquidity": old_liquidity,
        "refresh_info": old_refresh_info,
        "source_status": source_status,
    }
    if write:
        tmp_path = NEWS_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, NEWS_PATH)
    if verbose:
        print(f"\n扫描 {len(raw)} -> 去重 {len(deduped)} -> 保留 {len(kept)} -> 丢弃 {len(deduped)-len(kept)}")
        for m in kept[:12]:
            print(f"  {m['level']} score={m['score']:<3} heat={m.get('heat',0):<6} {str(m['markets']):<20} {m['title'][:40]}")
    return payload


def _news_output(payload, do_score=False):
    """复盘用输出摘要（不落 news.json，只进运行日志）。"""
    out = {
        "updated_at": payload.get("updated_at"),
        "scanned": payload.get("scanned"), "dedup_removed": payload.get("dedup_removed"),
        "kept": payload.get("kept"), "dropped": payload.get("dropped"),
        "sources": {k: (f"{v.get('count', 0)}条" + (" 异常" if v.get("error") else ""))
                    for k, v in (payload.get("source_status") or {}).items()},
        "top_titles": [str(m.get("title", ""))[:36] for m in (payload.get("messages") or [])[:4]],
    }
    if do_score:
        lines = (payload.get("liquidity") or {}).get("lines") or {}
        if lines:
            out["liquidity_scores"] = {k: (lines.get(k) or {}).get("score") for k in ("GA", "A股", "SOX", "BTC")}
    return out


def get_news(force=False, verbose=False, write=True, do_score=False,
             refresh_mode="自动", max_age=None, trigger="auto"):
    """公共消息入口：TTL 内直接复用，过期才抓取；并发调用只跑一轮。

    force=True 穿透 TTL（等待正在进行的刷新结束后再抓）。
    do_score=True 时在同一把锁内重算流动性评分，避免与消息落盘互相覆盖。
    trigger: scheduler / manual / monitor / api / cli，只用于运行日志。
    """
    ttl = NEWS_TTL if max_age is None else max(0, int(max_age))
    cached = _cache.get("payload")
    mtime = _cache.get("mtime") or 0.0
    if cached is None:
        cached, mtime = _read_disk_news()
        if cached is not None:
            _cache.update(ts=time.time(), payload=cached, mtime=mtime)
    if not force and cached is not None and _payload_age(cached, mtime) <= ttl:
        runlog.log_event("news", "get_news", event="skip", status="skipped", trigger=trigger,
                         input={"force": force, "do_score": do_score, "ttl": ttl},
                         output={"reason": "TTL内复用快照",
                                 "age_seconds": round(_payload_age(cached, mtime), 1),
                                 "updated_at": cached.get("updated_at"),
                                 "messages": len(cached.get("messages") or [])})
        return cached
    if not _refresh_lock.acquire(blocking=bool(force)):
        # 另一轮正在刷新：返回现有快照，避免重复打上游
        runlog.log_event("news", "get_news", event="skip", status="busy", trigger=trigger,
                         input={"force": force, "do_score": do_score},
                         detail="另一轮抓取正在进行，返回现有快照")
        return cached or {"messages": [], "updated_at": "", "liquidity": None, "source_status": {}}
    try:
        cached = _cache.get("payload")
        mtime = _cache.get("mtime") or 0.0
        if not force and cached is not None and _payload_age(cached, mtime) <= ttl:
            return cached
        with runlog.trace("news", "get_news", trigger=trigger,
                          input={"force": force, "do_score": do_score,
                                 "refresh_mode": refresh_mode, "write": write, "ttl": ttl}) as t:
            payload = _fetch_payload(verbose=verbose, write=write, trigger=trigger)
            _cache.update(ts=time.time(), payload=payload,
                          mtime=os.path.getmtime(NEWS_PATH) if write and os.path.exists(NEWS_PATH) else time.time())
            if do_score:
                try:
                    import liquidity_score
                    liquidity_score.main(refresh_mode=refresh_mode, news=payload)
                    if write:
                        fresh, m = _read_disk_news()
                        if fresh is not None:
                            payload = fresh
                            _cache.update(ts=time.time(), payload=payload, mtime=m)
                except Exception as e:
                    print(f"  [流动性评分] 跳过: {type(e).__name__} {str(e)[:60]}")
                    t.add(liquidity_error=f"{type(e).__name__}: {str(e)[:80]}")
            t.set_output(_news_output(payload, do_score=do_score))
        return payload
    finally:
        _refresh_lock.release()


def run(verbose=True, do_score=True, write=True):
    """兼容旧入口：强制抓取一轮（默认顺带算流动性评分）。"""
    return get_news(force=True, verbose=verbose, write=write, do_score=do_score)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--interval", type=int, default=RULES["thresholds"]["refresh_seconds"])
    args = ap.parse_args()

    if args.loop:
        import runtime
        if runtime.server_running():
            print("检测到 server.py 正在运行，已禁用独立循环（消息抓取由服务端 5 分钟调度统一执行）")
            sys.exit(1)
        print(f"启动循环，每 {args.interval} 秒抓取一次（Ctrl+C 停止）")
        while True:
            try:
                get_news(force=True, verbose=True, do_score=False, write=True)
            except Exception as e:
                print(f"本轮失败: {type(e).__name__} {e}")
            time.sleep(args.interval)
    else:
        run()
