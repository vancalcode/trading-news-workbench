#!/usr/bin/env python3
"""A股市场适配器：新浪行情（主）+ 腾讯补充（换手/量比/PE）+ 新浪 K 线。

只处理 A 股代码（sh/sz/bj + 6 位数字），与 OKX 系的加密货币、美股完全隔离。
名称搜索走腾讯 smartbox（主）+ 东方财富 suggest（兜底，补北交所）。
"""
import json
import re
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime

from markets.base import MarketAdapter


def normalize_a_share(s):
    """A股代码规范化：600519 / sh600519 / 600519.SH -> sh600519。"""
    s = str(s or "").strip().lower()
    s = s.replace(".sh", "").replace(".sz", "").replace(".bj", "")
    s = re.sub(r"^(sh|sz|bj)", "", s)
    if not re.fullmatch(r"\d{6}", s):
        return None
    if s.startswith("920"):
        # 920 开头是北交所代码段（2024 年起启用），需先于沪市 9 开头判断
        return "bj" + s
    if s.startswith(("6", "9")):
        return "sh" + s
    if s.startswith(("0", "3")):
        return "sz" + s
    if s.startswith(("4", "8")):
        return "bj" + s
    return None


def _parse_sina(raw):
    """解析新浪 A 股行情（个股字段与指数一致，多出五档盘口）。"""
    out = {}
    for line in raw.split(";"):
        if '="' not in line:
            continue
        key = line.split("=")[0].replace("var hq_str_", "").strip()
        vals = line.split('"')[1].split(",")
        if len(vals) < 32:
            continue
        try:
            prev = float(vals[2]) if vals[2] else 0
            price = float(vals[3]) if vals[3] else 0
            if price <= 0:
                continue
            high = float(vals[4]) or price
            low = float(vals[5]) or price
            out[key] = {
                "key": key, "name": vals[0], "price": price, "prev_close": prev,
                "pct": ((price - prev) / prev * 100) if prev else 0,
                "high": high, "low": low,
                "open": float(vals[1]) if vals[1] else 0,
                "volume": float(vals[8]) if vals[8] else 0,
                "amount": float(vals[9]) if vals[9] else 0,
                "amplitude": ((high - low) / prev * 100) if prev else 0,
                "quote_date": vals[30] if len(vals) > 30 else "",
                "quote_time": vals[31] if len(vals) > 31 else "",
            }
        except (ValueError, IndexError):
            continue
    return out


def _parse_tencent_extra(raw):
    """腾讯行情补充：换手率、量比、市盈率、流通市值。返回 {key: {...}}"""
    out = {}
    for line in raw.split(";"):
        # 腾讯格式：v_sh688018="1~名称~代码~..." —— 用 v_ 前缀预筛
        if 'v_' not in line or '="' not in line:
            continue
        m = re.search(r'v_(\w+)="([^"]+)"', line)
        if not m:
            continue
        key = m.group(1)
        f = m.group(2).split("~")
        try:
            def num(i, d=0):
                return float(f[i]) if len(f) > i and f[i] else d
            out[key] = {
                "turnover": num(38),      # 换手率 %
                "pe": num(39),            # 市盈率 TTM
                "vol_ratio": num(49),     # 量比
                "float_mv": num(44),      # 流通市值(亿)
            }
        except (ValueError, IndexError):
            continue
    return out


def _fetch(url, referer, encoding="utf-8", timeout=10):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0", "Referer": referer})
    return urllib.request.urlopen(req, timeout=timeout).read().decode(encoding, errors="ignore")


# ---------- 名称搜索：腾讯 smartbox（主）+ 东方财富 suggest（兜底，补北交所） ----------
SMARTBOX_URL = "https://smartbox.gtimg.cn/s3/?v=2&q={kw}&t=all"
EASTMONEY_URL = ("https://searchapi.eastmoney.com/api/suggest/get?input={kw}"
                 "&type=14&token=D43BF722C8E33BDC906FB84D85E326E8&count={count}")
SEARCH_TTL = 60          # 名称搜索缓存秒数：避免每次按键都打外网
SEARCH_TIMEOUT = 6       # 单次远程搜索超时（秒）
_SEARCH_CACHE = {}       # {(keyword, limit): (时间戳, [(key, 名称, 拼音)], 数据源是否可用)}
_SEARCH_LOCK = threading.Lock()

# 东方财富 SecurityTypeName -> 市场前缀。只认 A 股（港股/美股/基金/债券/三板等一律跳过）
_EM_MARKETS = {"沪A": "sh", "深A": "sz", "京A": "bj", "科创板": "sh"}


def _decode_unicode(text):
    """解码接口返回的 \\uXXXX 转义；只替换转义序列，不影响原有中文等字符。"""
    return re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), str(text or ""))


def _key_from(market, code):
    """接口给出的市场前缀 + 6 位代码 -> 规范化 key；非法返回 None。"""
    m = str(market or "").strip().lower()
    c = str(code or "").strip()
    if m not in ("sh", "sz", "bj") or not re.fullmatch(r"\d{6}", c):
        return None
    return m + c


def _search_smartbox(kw):
    """腾讯 smartbox 名称搜索。返回 [(key, 名称, 拼音)]，只保留 A 股。

    接口格式：v_hint="市场~代码~名称~拼音~类型^..."，类型 GP-A 为主板/创业板，
    GP-A-KCB 为科创板；港股 GP、基金 LOF/ETF、REIT(FJ) 等一律过滤。
    """
    raw = _fetch(SMARTBOX_URL.format(kw=urllib.parse.quote(kw)), "https://gu.qq.com/",
                 encoding="utf-8", timeout=SEARCH_TIMEOUT)
    m = re.search(r'v_hint="([^"]*)"', raw)
    hint = m.group(1) if m else ""
    out = []
    for row in _decode_unicode(hint).split("^"):
        parts = row.split("~")
        if len(parts) < 5:
            continue
        market, code, name, pinyin, typ = parts[0], parts[1], parts[2], parts[3], parts[4]
        if not (typ == "GP-A" or typ.startswith("GP-A-")):
            continue
        key = _key_from(market, code)
        if key:
            out.append((key, name, pinyin))
    return out


def _search_eastmoney(kw, count=10):
    """东方财富 suggest 名称搜索（兜底）。返回 [(key, 名称, 拼音)]，只保留 A 股。

    腾讯 smartbox 未收录北交所标的（如 920982 锦波生物），由本接口补齐。
    """
    raw = _fetch(EASTMONEY_URL.format(kw=urllib.parse.quote(kw), count=int(count)),
                 "https://www.eastmoney.com/", encoding="utf-8", timeout=SEARCH_TIMEOUT)
    data = json.loads(raw)
    rows = ((data or {}).get("QuotationCodeTable") or {}).get("Data") or []
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        market = _EM_MARKETS.get(str(r.get("SecurityTypeName") or ""))
        if not market:
            continue
        key = _key_from(market, r.get("Code"))
        if key:
            out.append((key, str(r.get("Name") or ""), str(r.get("PinYin") or "")))
    return out


def _dedupe_rows(rows):
    """按 key 去重，保持原有顺序（先出现的优先）。"""
    seen, out = set(), []
    for key, name, pinyin in rows:
        if key in seen:
            continue
        seen.add(key)
        out.append((key, name, pinyin))
    return out


def _query_remote(kw, limit):
    """远程名称搜索。返回 ([(key, 名称, 拼音)], 数据源是否可用)。

    先查腾讯 smartbox；腾讯无结果（或失败）时用东方财富兜底，补北交所等未收录标的。
    """
    rows, ok = [], False
    try:
        rows = _search_smartbox(kw)
        ok = True
    except Exception as e:
        print(f"[个股] 名称搜索(腾讯)失败: {type(e).__name__} {e}")
    if rows:
        return _dedupe_rows(rows)[:limit], True
    try:
        rows = _dedupe_rows(rows + _search_eastmoney(kw, count=max(limit, 10)))
        ok = True
    except Exception as e:
        print(f"[个股] 名称搜索(东财)失败: {type(e).__name__} {e}")
    return rows[:limit], ok


def _search_cached(kw, limit):
    """带 TTL 的名称搜索缓存。返回 ([(key, 名称, 拼音)], 数据源是否可用)。"""
    cache_key = (kw, limit)
    now = time.time()
    with _SEARCH_LOCK:
        hit = _SEARCH_CACHE.get(cache_key)
        if hit and now - hit[0] < SEARCH_TTL:
            return hit[1], hit[2]
    rows, ok = _query_remote(kw, limit)
    with _SEARCH_LOCK:
        _SEARCH_CACHE[cache_key] = (now, rows, ok)
        if len(_SEARCH_CACHE) > 256:
            # 简单清理过期项，避免缓存无限增长
            for k in [k for k, v in _SEARCH_CACHE.items() if now - v[0] >= SEARCH_TTL]:
                _SEARCH_CACHE.pop(k, None)
    return rows, ok


class CNMarket(MarketAdapter):
    id = "cn"
    label = "A股"
    short_label = "A股"
    icon = "🇨🇳"
    supports_short = False
    quote_max_age = 180
    quote_source = "新浪行情"
    kline_source = "sina"

    def matches_key(self, key):
        return bool(re.fullmatch(r"(sh|sz|bj)\d{6}", str(key or "")))

    def normalize(self, raw):
        s = str(raw or "").strip().lower().replace(" ", "")
        if not s:
            return None, "请输入标的代码或名称"
        key = normalize_a_share(s)
        if key:
            return key, None
        return None, "A股请输入 6 位代码（如 600519）"

    def display_code(self, key):
        return re.sub(r"^(sh|sz|bj)", "", str(key or ""))

    def search(self, keyword, limit=10):
        """A股搜索建议：代码走本地快路径（不联网）；名称/拼音/关键词走远程搜索（60 秒缓存）。"""
        kw = str(keyword or "").strip()
        if not kw:
            return []
        try:
            limit = max(1, min(int(limit or 10), 30))
        except (TypeError, ValueError):
            limit = 10
        key = normalize_a_share(kw.lower().replace(" ", ""))
        if key:
            return [self._item(key)]
        rows, _ok = _search_cached(kw, limit)
        return [self._item(k, n, p) for k, n, p in rows[:limit]]

    def resolve_name(self, keyword):
        """按名称/拼音解析为唯一 A 股。返回 (key, 股票中文名, 提示信息)。

        供 watchlist.add 兜底使用：
          · key 非空：唯一命中（多条时要求有一条名称完全同名）
          · key 为空且提示非空：多条匹配（歧义）或未找到，提示可直接展示给用户
        """
        kw = str(keyword or "").strip()
        if not kw:
            return None, "", "请输入标的代码或名称"
        key = normalize_a_share(kw.lower().replace(" ", ""))
        if key:
            return key, "", ""
        rows, ok = _search_cached(kw, 10)
        if not rows:
            if not ok:
                return None, "", "名称搜索暂不可用，请改用 6 位代码添加（如 600519）"
            return None, "", f"未找到 A 股「{kw}」，可输入 6 位代码（如 600519）或股票名称（如 贵州茅台）"
        exact = [r for r in rows if r[1] == kw]
        if len(exact) == 1:
            return exact[0][0], exact[0][1], ""
        if len(rows) == 1:
            return rows[0][0], rows[0][1], ""
        names = "、".join(f"{n or k} {k[2:]}" for k, n, _p in rows[:5])
        return None, "", f"找到多只匹配「{kw}」的股票：{names}；请从下拉建议中选择"

    def _item(self, key, name="", pinyin=""):
        """构造搜索建议项（字段与美股/加密适配器保持一致）。"""
        base = key[2:]
        name = str(name or "").strip()
        return {
            "key": key, "instId": key, "base": base, "name": name,
            "pinyin": str(pinyin or "").strip().lower(), "type": "A股",
            "label": f"{name} {base}" if name else base,
            "market": self.label, "market_id": self.id,
        }

    def fetch_quotes(self, keys):
        a_keys = [k for k in keys if self.matches_key(k)]
        if not a_keys:
            return {}
        quotes = {}
        try:
            raw = _fetch("https://hq.sinajs.cn/list=" + ",".join(a_keys),
                         "https://finance.sina.com.cn/", encoding="gbk")
            quotes.update(_parse_sina(raw))
        except Exception as e:
            print(f"[个股] 新浪行情失败: {type(e).__name__} {e}")

        if quotes:
            try:
                extra = _fetch("https://qt.gtimg.cn/q=" + ",".join(a_keys),
                               "https://gu.qq.com/", encoding="gbk")
                ex = _parse_tencent_extra(extra)
                for k, q in quotes.items():
                    q.update(ex.get(k, {}))
            except Exception as e:
                print(f"[个股] 腾讯补充失败: {type(e).__name__} {e}")
        return {k: self.stamp(q) for k, q in quotes.items()}

    def fetch_kline(self, key, period, limit=120, cached=False):
        import technical
        limit = max(1, int(limit or 120))
        if period == "1D":
            if cached:
                return technical.fetch_kline_cached(key, datalen=limit)
            return technical.fetch_kline(key, datalen=limit)
        scale = {"60m": 60, "15m": 15, "5m": 5}.get(period)
        if not scale:
            raise ValueError(f"不支持的周期：{period}")
        if cached:
            return technical.fetch_intraday_cached(key, scale=scale, datalen=limit)
        return technical.fetch_intraday_kline(key, scale=scale, datalen=limit)

    # ---------- 交易时段 ----------
    @staticmethod
    def _trading_day(now):
        import trading_session
        return trading_session.is_trading_day(now)

    def is_market_open(self, now=None):
        now = now or datetime.now()
        ok, _ = self._trading_day(now)
        if not ok:
            return False
        hm = now.hour * 60 + now.minute
        return (9 * 60 + 30 <= hm <= 11 * 60 + 30) or (13 * 60 <= hm <= 15 * 60)

    def session_reason(self, now=None):
        now = now or datetime.now()
        ok, reason = self._trading_day(now)
        if not ok:
            return reason
        if not self.is_market_open(now):
            return "非连续竞价时段"
        return ""

    def relative_basis(self, key, market_pct=0.0, btc_pct=0.0):
        return "大盘", market_pct
