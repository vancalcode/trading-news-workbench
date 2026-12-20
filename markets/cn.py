#!/usr/bin/env python3
"""A股市场适配器：新浪行情（主）+ 腾讯补充（换手/量比/PE）+ 新浪 K 线。

只处理 A 股代码（sh/sz/bj + 6 位数字），与 OKX 系的加密货币、美股完全隔离。
"""
import re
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
        key, err = self.normalize(keyword)
        if err or not key:
            return []
        return [{"key": key, "instId": key, "base": key[2:], "name": "",
                 "type": "A股", "label": key[2:], "market": self.label,
                 "market_id": self.id}]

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
        import technical
        cfg = (technical.RULES.get("trade_calendar") or {})
        d = now.date()
        if cfg.get("skip_weekend", True) and d.weekday() >= 5:
            return False, "周末"
        if d.strftime("%Y-%m-%d") in (cfg.get("holidays") or []):
            return False, "节假日"
        return True, ""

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
