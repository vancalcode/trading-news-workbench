#!/usr/bin/env python3
"""兼容层：保留旧的 okx.* 调用入口，实际实现已拆分到：

  markets/okx_client.py  —— OKX V5 公开接口客户端（纯传输层）
  markets/crypto.py      —— 加密货币市场适配器
  markets/us.py          —— 美股市场适配器

新代码请直接使用 ``markets`` 包，不要在这里继续加逻辑。
"""
from markets import okx_client, registry
from markets.crypto import ALIASES as _CRYPTO_ALIASES, CRYPTO_BASES
from markets.us import ALIASES as _US_ALIASES

# 兼容旧引用：合并两套别名（仅用于展示/CLI，不参与市场路由）
ALIASES = {**_CRYPTO_ALIASES, **_US_ALIASES}

fetch_quote = okx_client.fetch_quote
fetch_quotes = okx_client.fetch_quotes
fetch_kline = okx_client.fetch_kline
fetch_kline_cached = okx_client.fetch_kline_cached
to_quote = okx_client.to_quote


def _name_for(base):
    words = ALIASES.get(str(base or "").upper())
    return words[0] if words else ""


def normalize(raw):
    """兼容旧接口：返回 (instId, error)，不带 okx_ 前缀。"""
    key, err = registry.normalize(raw)
    if key and key.startswith("okx_"):
        return key[4:], None
    if key and not err:
        return None, "不是 OKX 标的"
    return None, err


def search(keyword, limit=12):
    """兼容旧接口：只返回 OKX 系标的（加密货币 + 美股）。"""
    out = []
    for a in registry.all_markets():
        if a.id not in ("crypto", "us"):
            continue
        for it in a.search(keyword, limit=limit):
            out.append({k: it.get(k) for k in ("instId", "base", "name", "type", "label")})
    return out[:limit]


if __name__ == "__main__":
    import sys
    q = " ".join(sys.argv[1:]) or "英伟达"
    print("normalize:", normalize(q))
    for item in search(q):
        print(" ", item["instId"], item["label"], item["type"])
