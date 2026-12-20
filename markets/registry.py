#!/usr/bin/env python3
"""市场注册表：按 key 路由到对应市场适配器，并统一规范化/搜索入口。"""
from markets.cn import CNMarket
from markets.crypto import CryptoMarket
from markets.futures import FuturesMarket
from markets.fx import FXMarket
from markets.us import USMarket

# 路由顺序：A股 → 美股 → 加密货币 → 占位市场（外汇/期货）
# 美股必须排在加密货币之前：两者共用 okx_ 前缀，由基础代码归属区分。
_ADAPTERS = [CNMarket(), USMarket(), CryptoMarket(), FXMarket(), FuturesMarket()]


def all_markets(include_unavailable=False):
    return [a for a in _ADAPTERS if include_unavailable or a.available]


def get(market_id):
    for a in _ADAPTERS:
        if a.id == market_id:
            return a
    return None


def for_key(key):
    """返回 key 所属市场适配器；未识别返回 None。"""
    if not key:
        return None
    for a in _ADAPTERS:
        if not a.available:
            continue
        try:
            if a.matches_key(key):
                return a
        except Exception:
            continue
    return None


def market_id_of(key):
    a = for_key(key)
    return a.id if a else ""


def label_of(key):
    a = for_key(key)
    return a.label if a else ""


def display_code(key):
    a = for_key(key)
    return a.display_code(key) if a else str(key or "")


def normalize(raw):
    """把用户输入解析为 (规范化 key, 错误信息)。"""
    s = str(raw or "").strip().lower()
    if not s:
        return None, "请输入标的代码或名称"

    # 显式市场前缀优先，避免同名代码歧义
    explicit = None
    if s.startswith(("us_", "us-")):
        explicit = "us"
    elif s.startswith(("crypto_", "crypto-")):
        explicit = "crypto"
    elif s.startswith(("fx_", "fx-")):
        explicit = "fx"
    elif s.startswith(("fut_", "fut-")):
        explicit = "futures"
    elif s.startswith("okx_"):
        # 兼容既有 okx_ 存储 key：按基础代码归属到美股或加密货币
        from markets.us import US_BASES
        base = s[4:].split("-")[0].upper()
        explicit = "us" if base in US_BASES else "crypto"

    if explicit:
        a = get(explicit)
        if not a or not a.available:
            return None, f"{explicit} 市场尚未接入"
        return a.normalize(raw)

    errors = []
    for a in all_markets():
        try:
            key, err = a.normalize(raw)
        except Exception as e:
            key, err = None, f"{type(e).__name__}: {e}"
        if key:
            return key, None
        if err:
            errors.append(err)
    # 优先展示非 A 股适配器的错误，再附 A 股提示
    if len(errors) >= 2:
        return None, errors[1] + "；" + errors[0]
    return None, (errors[-1] if errors else "无法识别的标的")


def search(keyword, limit=10):
    """跨市场搜索，结果带 market / market_id / key 字段。"""
    out = []
    for a in all_markets():
        try:
            items = a.search(keyword, limit=limit)
        except Exception as e:
            print(f"[市场搜索] {a.id} 失败: {type(e).__name__} {e}")
            items = []
        for it in items:
            it.setdefault("key", it.get("instId") or "")
            it.setdefault("market_id", a.id)
            it.setdefault("market", a.label)
            out.append(it)
    return out[:limit]


def list_public():
    return [a.public_info() for a in all_markets()]
