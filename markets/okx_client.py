#!/usr/bin/env python3
"""OKX V5 公开接口客户端（纯传输层，不含任何市场分类逻辑）。

加密货币模块与美股模块共用本客户端，但各自维护自己的别名、标的范围、
交易时段与基准；本文件不感知「哪个是币、哪个是美股」。
"""
import json
import time
import threading
import urllib.parse
import urllib.request

BASE_URL = "https://www.okx.com/api/v5"
_CATALOG_CACHE = {"ts": 0, "items": []}
_CATALOG_TTL = 3600          # 标的目录 1 小时拉一次
_lock = threading.Lock()

PERIOD_TO_BAR = {"1D": "1D", "60m": "1H", "15m": "15m", "5m": "5m"}


def _fetch(path, params=None, timeout=12):
    url = BASE_URL + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0", "Referer": "https://www.okx.com/"})
    raw = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")
    data = json.loads(raw)
    if data.get("code") != "0":
        raise RuntimeError(f"OKX error {data.get('code')}: {data.get('msg', '')}")
    return data.get("data") or []


def catalog():
    """拉全量 SPOT + SWAP 标的目录，带缓存。失败时退回上次结果。"""
    with _lock:
        now = time.time()
        if _CATALOG_CACHE["items"] and now - _CATALOG_CACHE["ts"] < _CATALOG_TTL:
            return _CATALOG_CACHE["items"]
        items = []
        for inst_type in ("SPOT", "SWAP"):
            try:
                rows = _fetch("/public/instruments", {"instType": inst_type}, timeout=15)
                for r in rows:
                    if r.get("state") != "live":
                        continue
                    items.append({
                        "instId": r.get("instId", ""),
                        "base": r.get("baseCcy") or (r.get("instId", "").split("-")[0]),
                        "quote": r.get("quoteCcy") or "USDT",
                        "type": inst_type,
                        "name": r.get("name") or "",
                    })
            except Exception as e:
                print(f"[OKX] {inst_type} 目录拉取失败: {type(e).__name__} {str(e)[:60]}")
        if items:
            _CATALOG_CACHE["ts"] = now
            _CATALOG_CACHE["items"] = items
        return _CATALOG_CACHE["items"]


def has_inst(inst_id):
    """目录中是否存在该 instId。目录拉取失败（为空）时返回 None，交由调用方降级。"""
    items = catalog()
    if not items:
        return None
    want = str(inst_id or "").upper()
    return any(it["instId"].upper() == want for it in items)


def preferred_inst(base, prefer_spot=True):
    """只给基础代码时选默认 instId：加密货币现货优先，美股走永续。"""
    base = str(base or "").upper()
    items = catalog()
    if prefer_spot:
        for it in items:
            if it["instId"] == f"{base}-USDT" and it["type"] == "SPOT":
                return it["instId"]
    for it in items:
        if it["instId"] == f"{base}-USDT-SWAP" and it["type"] == "SWAP":
            return it["instId"]
    for it in items:
        if it["base"].upper() == base and it["quote"] == "USDT":
            return it["instId"]
    if not prefer_spot:
        for it in items:
            if it["instId"] == f"{base}-USDT" and it["type"] == "SPOT":
                return it["instId"]
    return None


def to_quote(inst_id, row):
    """ticker -> 统一 quote dict。market 字段由所属适配器 stamp 补全。"""
    last = float(row.get("last") or 0)
    op = float(row.get("open24h") or 0)
    hi = float(row.get("high24h") or last)
    lo = float(row.get("low24h") or last)
    ts = int(row.get("ts") or 0) / 1000
    return {
        "key": "okx_" + inst_id,
        "name": inst_id.split("-")[0],
        "price": last, "prev_close": op,
        "pct": ((last - op) / op * 100) if op else 0,
        "high": hi, "low": lo,
        "open": op,
        "volume": float(row.get("vol24h") or 0),
        "amount": float(row.get("volCcy24h") or 0),
        "amplitude": ((hi - lo) / op * 100) if op else 0,
        "quote_time": time.strftime("%H:%M:%S", time.localtime(ts)) if ts else "",
        "quote_date": time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else "",
    }


def fetch_quote(inst_id):
    rows = _fetch("/market/ticker", {"instId": inst_id})
    if not rows:
        return None
    return to_quote(inst_id, rows[0])


def fetch_quotes(inst_ids, workers=8):
    """并发拉多个 instId，返回 {okx_INST: quote}。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    out = {}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(fetch_quote, i): i for i in inst_ids}
        for fut in as_completed(futs):
            inst = futs[fut]
            try:
                q = fut.result()
                if q:
                    out["okx_" + inst] = q
            except Exception as e:
                print(f"[OKX] 报价失败 {inst}: {type(e).__name__} {str(e)[:60]}")
    return out


_KL_CACHE = {}
_KL_LOCK = threading.Lock()
_KL_TTL = {"1D": 1800, "4H": 900, "1H": 300, "30m": 60, "15m": 45, "5m": 20, "1m": 15}


def fetch_kline(inst_id, bar="15m", limit=120):
    """拉 OKX K 线并转为 {day, open, high, low, close, volume}（时间正序）。"""
    rows = _fetch("/market/candles", {"instId": inst_id, "bar": bar, "limit": min(int(limit), 300)})
    bars = []
    for r in reversed(rows):
        try:
            ts = int(r[0]) / 1000
            bars.append({
                "day": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
                "open": float(r[1]), "high": float(r[2]),
                "low": float(r[3]), "close": float(r[4]),
                "volume": float(r[5] or 0),
            })
        except (ValueError, IndexError):
            continue
    return bars


def fetch_kline_cached(inst_id, bar="15m", limit=120):
    """带 TTL 的 K 线缓存：按周期分级，避免每轮研判重复打接口。"""
    key = (inst_id, bar, limit)
    now = time.time()
    with _KL_LOCK:
        hit = _KL_CACHE.get(key)
        if hit and now - hit[0] < _KL_TTL.get(bar, 45):
            return hit[1]
    bars = fetch_kline(inst_id, bar, limit)
    if bars:
        with _KL_LOCK:
            _KL_CACHE[key] = (now, bars)
    return bars if bars else (hit[1] if hit else [])


def fetch_kline_for_period(inst_id, period, limit=120, cached=False):
    bar = PERIOD_TO_BAR.get(period)
    if not bar:
        raise ValueError(f"不支持的周期：{period}")
    if cached:
        return fetch_kline_cached(inst_id, bar, limit)
    return fetch_kline(inst_id, bar, limit)


def _re_inst(s):
    """是否为完整 OKX instId 形式，如 btc-usdt / nvda-usdt-swap。"""
    return bool(s.count("-") >= 1 and s.upper().endswith(("USDT", "USDC", "USD")))


def is_inst_like(raw):
    return _re_inst(str(raw or "").strip().lower().replace(" ", "").replace("_", "-"))


def search_insts(keyword, aliases, allowed_bases=None, exclude_bases=None,
                 default_bases=None, spot_bases=None, limit=12):
    """在 OKX 目录里按别名/代码/前缀搜索，限定在 allowed_bases / exclude_bases 范围内。

    aliases: {BASE: [中文别名, 英文别名, ...]}（由各市场模块提供）
    allowed_bases: 允许出现的基础代码集合（None=不限制）
    exclude_bases: 排除的基础代码集合（如加密货币搜索排除美股代码）
    spot_bases: 优先现货（同基础代码出现 SWAP 时降权）的基础代码集合
    """
    spot_set = {b.upper() for b in (spot_bases or [])}
    alias_to_code = {}
    for code, words in (aliases or {}).items():
        for w in words:
            alias_to_code[str(w).lower()] = code
    allowed = {b.upper() for b in allowed_bases} if allowed_bases else None
    excluded = {b.upper() for b in (exclude_bases or [])}

    def name_for(base):
        words = (aliases or {}).get(base.upper())
        return words[0] if words else ""

    def keep(it):
        base = it["base"].upper()
        if allowed is not None and base not in allowed:
            return False
        if base in excluded:
            return False
        return True

    kw = str(keyword or "").strip().lower().replace(" ", "")
    if not kw:
        bases = list(default_bases or [])
        out = []
        for b in bases:
            if allowed is not None and b.upper() not in allowed:
                continue
            inst = preferred_inst(b, prefer_spot=not _looks_like_stock(b))
            if inst:
                out.append({"instId": inst, "base": b, "name": name_for(b),
                            "type": "SPOT" if "-SWAP" not in inst else "SWAP",
                            "label": f"{b} · {name_for(b)}" if name_for(b) else b})
        return out[:limit]

    scored = {}
    alias_code = alias_to_code.get(kw)
    if not alias_code:
        for alias, c in alias_to_code.items():
            if len(alias) >= 2 and alias in kw:
                alias_code = c
                break

    for it in catalog():
        if not keep(it):
            continue
        base = it["base"].upper()
        inst = it["instId"]
        score = 0
        if alias_code and base == alias_code:
            score = 100
        elif base == kw.upper():
            score = 95
        elif base.startswith(kw.upper()):
            score = 80
        elif kw.upper() in inst:
            score = 60
        elif it["name"] and kw in it["name"].lower():
            score = 50
        if not score:
            continue
        # 同一基础代码只留一个推荐 instId：USDT 计价优先，避免冷门交易对抢前面
        if it.get("quote") == "USDT":
            score += 12
        elif it.get("quote") == "USDC":
            score += 6
        if "SWAP" in inst and base in spot_set:
            score -= 8
        prev = scored.get(base)
        if not prev or score > prev[0]:
            scored[base] = (score, it)

    ranked = sorted(scored.values(), key=lambda x: (-x[0], x[1]["base"]))
    out = []
    for _sc, it in ranked:
        nm = name_for(it["base"])
        out.append({
            "instId": it["instId"], "base": it["base"], "name": nm,
            "type": it["type"],
            "label": f"{it['base']} · {nm}" if nm else it["instId"],
        })
    return out[:limit]


def _looks_like_stock(base):
    """仅用于搜索空词的默认推荐：已知美股代码走永续。"""
    return str(base or "").upper() in {
        "NVDA", "SOXL", "SOXS", "AAPL", "MSFT", "GOOGL", "AMZN", "META",
        "TSLA", "AMD", "AVGO", "TSM", "QQQ", "SPY", "MU", "COIN", "MSTR",
    }
