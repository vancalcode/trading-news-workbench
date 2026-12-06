#!/usr/bin/env python3
"""
OKX 公开行情 + 标的搜索 —— 个股盯盘的非 A 股数据源

设计目标：用户输什么都能尽量搜到。三路匹配：
  1. 中文别名（英伟达 -> NVDA、比特币 -> BTC、三倍做多半导体 -> SOXL）
  2. 代码精确/前缀（nvda、NVDA、BTC-USDT、soxl）
  3. OKX 全量 instruments 动态目录（SPOT + SWAP），不硬编码标的

 OKX V5 公开接口无需认证：
   /api/v5/public/instruments?instType=SPOT|SWAP
   /api/v5/market/ticker?instId=...
   /api/v5/market/candles?instId=...&bar=15m&limit=120

K 线 bars 与 technical.py 一致：{day, open, high, low, close, volume}
OKX 返回最新在前，本模块统一反转为时间正序。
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

# 常用中文别名 -> 基础代码。搜索与直接输入都走这张表。
ALIASES = {
    "BTC": ["比特币", "大饼", "bitcoin", "btc"],
    "ETH": ["以太坊", "以太", "ethereum", "eth"],
    "SOL": ["索拉纳", "solana", "sol"],
    "BNB": ["币安币", "bnb"],
    "XRP": ["瑞波", "xrp"],
    "DOGE": ["狗狗币", "doge"],
    "ADA": ["艾达币", "ada"],
    "AVAX": ["雪崩", "avax"],
    "LINK": ["链环", "link"],
    "NVDA": ["英伟达", "nvidia", "nvda", "显卡"],
    "SOXL": ["三倍做多半导体", "半导体三倍", "三倍半导体", "soxl"],
    "SOXS": ["三倍做空半导体", "soxs"],
    "AAPL": ["苹果", "apple", "aapl"],
    "MSFT": ["微软", "microsoft", "msft"],
    "GOOGL": ["谷歌", "google", "googl"],
    "AMZN": ["亚马逊", "amazon", "amzn"],
    "META": ["脸书", "facebook", "meta"],
    "TSLA": ["特斯拉", "tesla", "tsla"],
    "AMD": ["超微", "amd"],
    "AVGO": ["博通", "avgo"],
    "TSM": ["台积电", "tsm"],
    "QQQ": ["纳指ETF", "纳指三倍", "纳斯达克", "纳指", "qqq"],
    "SPY": ["标普ETF", "标普500", "spy"],
    "MU": ["美光", "micron", "mu"],
    "COIN": ["coinbase", "coin"],
    "MSTR": ["微策略", "mstr"],
}
_ALIAS_TO_CODE = {}
for _code, _words in ALIASES.items():
    for _w in _words:
        _ALIAS_TO_CODE[_w.lower()] = _code

# 加密类基础代码：相对强弱用 BTC 作基准；股票永续不适用相对大盘，显示「—」
CRYPTO_BASES = {"BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX",
                "LINK", "DOT", "LTC", "TRX", "TON", "SUI", "ARB", "OP", "APT"}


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


def _catalog():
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


def _preferred_inst(base):
    """用户只输代码/别名时，选一个默认 instId：现货优先，股票走永续。"""
    base = base.upper()
    items = _catalog()
    if base in CRYPTO_BASES:
        for it in items:
            if it["instId"] == f"{base}-USDT" and it["type"] == "SPOT":
                return it["instId"]
    for it in items:
        if it["instId"] == f"{base}-USDT-SWAP" and it["type"] == "SWAP":
            return it["instId"]
    for it in items:
        if it["base"] == base and it["quote"] == "USDT":
            return it["instId"]
    return None


def normalize(raw):
    """把用户输入解析为 (instId, error)。例如 英伟达 / NVDA / BTC-USDT -> instId。"""
    s = str(raw or "").strip().lower().replace(" ", "").replace("_", "-")
    if not s:
        return None, "请输入标的代码或名称"
    if re_inst(s):
        return s.upper(), None
    code = _ALIAS_TO_CODE.get(s)
    if not code:
        # 中文别名可能是长串的子串，做一次包含匹配
        for alias, c in _ALIAS_TO_CODE.items():
            if len(alias) >= 2 and (alias in s or s in alias):
                code = c
                break
    if not code:
        code = s.upper()
    inst = _preferred_inst(code)
    if not inst:
        return None, f"OKX 未找到「{raw}」对应的标的，可试试完整代码如 NVDA-USDT-SWAP"
    return inst, None


def re_inst(s):
    """是否为完整 OKX instId 形式，如 btc-usdt / nvda-usdt-swap。"""
    return bool(s.count("-") >= 1 and s.upper().endswith(("USDT", "USDC", "USD")))


def search(keyword, limit=12):
    """
    宽容搜索：返回 [{instId, base, name, type, label}]。
    匹配顺序：别名精确 > 代码精确 > 代码前缀 > 名称包含。
    """
    kw = str(keyword or "").strip().lower().replace(" ", "")
    if not kw:
        # 空词返回常用标的，便于用户直接点选
        bases = ["BTC", "ETH", "SOL", "NVDA", "SOXL", "AAPL", "TSLA", "QQQ", "SPY"]
        out = []
        for b in bases:
            inst = _preferred_inst(b)
            if inst:
                out.append({"instId": inst, "base": b,
                            "name": _name_for(b), "type": "SPOT" if "-SWAP" not in inst else "SWAP",
                            "label": f"{b} · {_name_for(b)}"})
        return out[:limit]

    scored = {}
    # 1) 别名命中 -> 对应代码
    alias_code = _ALIAS_TO_CODE.get(kw)
    if not alias_code:
        for alias, c in _ALIAS_TO_CODE.items():
            if len(alias) >= 2 and alias in kw:
                alias_code = c
                break

    for it in _catalog():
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
        # 同一基础币只留一个推荐 instId：USDT 计价的现货/永续优先，
        # 否则搜 btc 会被 BTC-PLN、ETH-BTC 这类交易对抢到前面。
        if it.get("quote") == "USDT":
            score += 12
        elif it.get("quote") == "USDC":
            score += 6
        if "SWAP" in inst and base in CRYPTO_BASES:
            score -= 8
        prev = scored.get(base)
        if not prev or score > prev[0]:
            scored[base] = (score, it)

    ranked = sorted(scored.values(), key=lambda x: (-x[0], x[1]["base"]))
    out = []
    for _sc, it in ranked:
        nm = _name_for(it["base"])
        out.append({
            "instId": it["instId"], "base": it["base"], "name": nm,
            "type": it["type"],
            "label": f"{it['base']} · {nm}" if nm else it["instId"],
        })
    return out[:limit]


def _name_for(base):
    words = ALIASES.get(base.upper())
    return words[0] if words else ""


def to_quote(inst_id, row):
    """ticker -> 统一 quote dict（与 watchlist A 股结构对齐）。"""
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
        "market": "OKX",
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


def fetch_kline(inst_id, bar="15m", limit=120):
    """拉 OKX K 线并转为 technical.py 格式（时间正序）。"""
    rows = _fetch("/market/candles", {"instId": inst_id, "bar": bar, "limit": limit})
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


if __name__ == "__main__":
    import sys
    q = " ".join(sys.argv[1:]) or "英伟达"
    print("normalize:", normalize(q))
    for item in search(q):
        print(" ", item["instId"], item["label"], item["type"])
