#!/usr/bin/env python3
"""美股市场适配器（OKX 美股永续合约，如 NVDA-USDT-SWAP / SOXL-USDT-SWAP）。

与加密货币模块分开：别名表、标的范围、交易时段（美东常规时段）与基准都独立，
后续若要接真实美股行情源，只需替换本模块的 fetch_quotes / fetch_kline。
存储 key 沿用 ``okx_<instId>`` 以兼容既有本地库与持仓记录。
"""
from datetime import datetime

from markets import okx_client
from markets.base import MarketAdapter

ALIASES = {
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

US_BASES = set(ALIASES.keys())

_ALIAS_TO_CODE = {}
for _code, _words in ALIASES.items():
    for _w in _words:
        _ALIAS_TO_CODE[_w.lower()] = _code


def _base_of_key(key):
    s = str(key or "")
    for prefix in ("okx_", "us_"):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    return s.split("-")[0].upper()


def _us_market_open(now):
    """美东常规交易时段 09:30–16:00（未含美股节假日日历，节假日由报价过期兜底）。"""
    try:
        from zoneinfo import ZoneInfo
        et = now.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        # 无 tzdata 时按北京时间近似：21:30–04:00（冬令时口径）
        hm = now.hour * 60 + now.minute
        return now.weekday() < 5 and (hm >= 21 * 60 + 30 or hm < 4 * 60)
    if et.weekday() >= 5:
        return False
    hm = et.hour * 60 + et.minute
    return 9 * 60 + 30 <= hm < 16 * 60


class USMarket(MarketAdapter):
    id = "us"
    label = "美股"
    short_label = "美股"
    icon = "🇺🇸"
    supports_short = True
    quote_max_age = 120
    quote_source = "OKX V5"
    kline_source = "okx"

    def matches_key(self, key):
        s = str(key or "")
        if s.startswith("us_"):
            return True
        if not s.startswith("okx_"):
            return False
        return _base_of_key(s) in US_BASES

    def normalize(self, raw):
        s = str(raw or "").strip().lower().replace(" ", "").replace("_", "-")
        if s.startswith(("us-", "okx-")):
            s = s.split("-", 1)[1]
        if not s:
            return None, "请输入标的代码或名称"
        if okx_client.is_inst_like(s):
            inst = s.upper()
            base = inst.split("-")[0]
            if base not in US_BASES:
                return None, f"「{raw}」不是美股标的"
            exists = okx_client.has_inst(inst)
            if exists is False:
                # 用户写 NVDA-USDT 但只有永续时，尝试永续
                alt = okx_client.preferred_inst(base, prefer_spot=False)
                if alt:
                    return "okx_" + alt, None
                return None, f"OKX 未找到美股标的「{inst}」"
            return "okx_" + inst, None
        code = _ALIAS_TO_CODE.get(s)
        if not code:
            for alias, c in _ALIAS_TO_CODE.items():
                if len(alias) >= 2 and (alias in s or s in alias):
                    code = c
                    break
        if not code:
            code = s.upper()
        if code not in US_BASES:
            return None, f"未找到美股「{raw}」，可试试代码如 NVDA / SOXL"
        inst = okx_client.preferred_inst(code, prefer_spot=False)
        if not inst:
            return None, f"OKX 未找到美股永续「{raw}」，可试试完整代码如 NVDA-USDT-SWAP"
        return "okx_" + inst, None

    def validate_key(self, key):
        if not self.matches_key(key):
            return False, "不是美股标的"
        inst = str(key)[4:] if str(key).startswith("okx_") else str(key)[3:]
        exists = okx_client.has_inst(inst)
        if exists is False:
            return False, f"OKX 未找到美股标的「{inst}」"
        return True, ""

    def display_code(self, key):
        s = str(key or "")
        for prefix in ("okx_", "us_"):
            if s.startswith(prefix):
                s = s[len(prefix):]
                break
        if s.upper().endswith("-USDT-SWAP"):
            return s[:-10] + " 永续"
        if s.upper().endswith("-USDT"):
            return s[:-5]
        return s

    def search(self, keyword, limit=10):
        items = okx_client.search_insts(
            keyword, ALIASES, allowed_bases=US_BASES,
            default_bases=["NVDA", "SOXL", "AAPL", "TSLA", "QQQ", "SPY"],
            spot_bases=set(), limit=limit)
        for it in items:
            it["key"] = "okx_" + it["instId"]
            it["market"] = self.label
            it["market_id"] = self.id
        return items

    def fetch_quotes(self, keys):
        inst_ids = []
        for k in keys:
            if not self.matches_key(k):
                continue
            inst_ids.append(str(k)[4:] if str(k).startswith("okx_") else str(k)[3:])
        if not inst_ids:
            return {}
        quotes = okx_client.fetch_quotes(inst_ids)
        return {k: self.stamp(q) for k, q in quotes.items()}

    def fetch_kline(self, key, period, limit=120, cached=False):
        s = str(key or "")
        inst = s[4:] if s.startswith("okx_") else s[3:] if s.startswith("us_") else s
        return okx_client.fetch_kline_for_period(inst, period, limit, cached=cached)

    def is_market_open(self, now=None):
        return _us_market_open(now or datetime.now())

    def session_reason(self, now=None):
        now = now or datetime.now()
        if self.is_market_open(now):
            return ""
        return "美股休市"

    def relative_basis(self, key, market_pct=0.0, btc_pct=0.0):
        # 美股永续暂不做相对大盘比较（保持原行为，后续可接 QQQ/SPY 基准）
        return None, 0.0
