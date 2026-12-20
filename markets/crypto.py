#!/usr/bin/env python3
"""加密货币市场适配器（OKX 现货/永续）。

与美股模块完全独立：只认识加密货币别名与基础代码，24×7 交易，
相对强弱以 BTC 为基准。存储 key 沿用 ``okx_<instId>`` 以兼容既有本地库与持仓记录。
"""
from datetime import datetime

from markets import okx_client
from markets.base import MarketAdapter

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
    "DOT": ["波卡", "dot"],
    "LTC": ["莱特币", "ltc"],
    "TRX": ["波场", "trx"],
    "TON": ["ton", "toncoin"],
    "SUI": ["sui"],
    "ARB": ["arbitrum", "arb"],
    "OP": ["optimism", "op"],
    "APT": ["aptos", "apt"],
}

CRYPTO_BASES = set(ALIASES.keys())

_ALIAS_TO_CODE = {}
for _code, _words in ALIASES.items():
    for _w in _words:
        _ALIAS_TO_CODE[_w.lower()] = _code


def _us_bases():
    from markets.us import US_BASES
    return US_BASES


def _base_of_key(key):
    s = str(key or "")
    for prefix in ("okx_", "crypto_"):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    return s.split("-")[0].upper()


class CryptoMarket(MarketAdapter):
    id = "crypto"
    label = "加密货币"
    short_label = "加密"
    icon = "₿"
    supports_short = True
    quote_max_age = 120
    quote_source = "OKX V5"
    kline_source = "okx"

    def matches_key(self, key):
        s = str(key or "")
        if s.startswith("crypto_"):
            return True
        if not s.startswith("okx_"):
            return False
        return _base_of_key(s) not in _us_bases()

    def normalize(self, raw):
        s = str(raw or "").strip().lower().replace(" ", "").replace("_", "-")
        if s.startswith(("crypto-", "okx-")):
            s = s.split("-", 1)[1]
        if not s:
            return None, "请输入标的代码或名称"
        if okx_client.is_inst_like(s):
            inst = s.upper()
            base = inst.split("-")[0]
            if base in _us_bases():
                return None, f"「{raw}」属于美股市场，请输入美股代码（如 {base}）"
            exists = okx_client.has_inst(inst)
            if exists is False:
                return None, f"OKX 未找到交易对「{inst}」"
            return "okx_" + inst, None
        code = _ALIAS_TO_CODE.get(s)
        if not code:
            for alias, c in _ALIAS_TO_CODE.items():
                if len(alias) >= 2 and (alias in s or s in alias):
                    code = c
                    break
        if not code:
            code = s.upper()
        if code in _us_bases():
            return None, f"「{raw}」属于美股市场，请输入美股代码（如 {code}）"
        inst = okx_client.preferred_inst(code, prefer_spot=True)
        if not inst:
            return None, f"OKX 未找到加密货币「{raw}」，可试试完整代码如 BTC-USDT"
        return "okx_" + inst, None

    def validate_key(self, key):
        if not self.matches_key(key):
            return False, "不是加密货币标的"
        inst = str(key)[4:] if str(key).startswith("okx_") else str(key)[7:]
        exists = okx_client.has_inst(inst)
        if exists is False:
            return False, f"OKX 未找到交易对「{inst}」"
        return True, ""

    def display_code(self, key):
        s = str(key or "")
        for prefix in ("okx_", "crypto_"):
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
            keyword, ALIASES, exclude_bases=_us_bases(),
            default_bases=["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE"],
            spot_bases=CRYPTO_BASES, limit=limit)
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
            inst_ids.append(str(k)[4:] if str(k).startswith("okx_") else str(k)[7:])
        if not inst_ids:
            return {}
        quotes = okx_client.fetch_quotes(inst_ids)
        return {k: self.stamp(q) for k, q in quotes.items()}

    def fetch_kline(self, key, period, limit=120, cached=False):
        s = str(key or "")
        inst = s[4:] if s.startswith("okx_") else s[7:] if s.startswith("crypto_") else s
        return okx_client.fetch_kline_for_period(inst, period, limit, cached=cached)

    def is_market_open(self, now=None):
        return True

    def session_reason(self, now=None):
        return ""

    def relative_basis(self, key, market_pct=0.0, btc_pct=0.0):
        base = _base_of_key(key)
        if base == "BTC" or base not in CRYPTO_BASES:
            return None, 0.0
        return "BTC", btc_pct
