#!/usr/bin/env python3
"""
板块资金流看板数据模块

数据源：新浪资金流历史接口（vip.stock.finance.sina.com.cn）
字段：netamount=净流入(元)，r0_net=超大单净额(主力资金)

输出 fund_flow.json：
  - 每个板块当日净流入、超大单净流入
  - 近3日/近5日累计净流入
  - 趋势：近3日 vs 前3日、近5日 vs 前5日，判断增强/减弱
  - 每个板块成分股的【相对资金流】Top10（点击板块查看）
    核心指标：资金强度 = 主力净额 / 流通市值 × 1000‰（已剔除市值规模影响）
    辅助指标：主力净占比 = 主力净额 / 成交额（相对成交额口径）
"""
import os
import json
import urllib.request
import time
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, "monitor_rules.json"), encoding="utf-8") as f:
    RULES = json.load(f)

SECTORS = [s for s in RULES.get("sectors", []) if s.get("fund_flow")]
FF_CFG = RULES.get("fund_flow", {})
SR_CFG = RULES.get("stock_rank", {})   # 成分股相对资金流配置
OUT_PATH = os.path.join(BASE, "fund_flow.json")
CACHE_TTL = FF_CFG.get("cache_ttl_seconds", 900)  # 内存缓存有效期（秒）
# 带时间戳的内存缓存：{"ts": time.time(), "data": ...}；刷新时按 TTL 或 force 穿透
HISTORY = {}        # {key: {"ts":..., "data": [day records]}}
MEMBER_CACHE = {}   # {node: {"ts":..., "data": [component stocks]}}
FLOW_CACHE = {"data": None, "ts": 0}  # 全市场个股资金流缓存


def _cache_get(cache, key, force=False):
    """命中且未过期（或 force=False）时返回缓存数据，否则 None。"""
    entry = cache.get(key)
    if not entry:
        return None
    if force or (time.time() - entry["ts"]) >= CACHE_TTL:
        return None
    return entry["data"]


def _cache_set(cache, key, data):
    cache[key] = {"ts": time.time(), "data": data}


def _fetch(url, retries=3):
    import time as _t
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Referer": "https://finance.sina.com.cn/",
            })
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read().decode("utf-8", errors="ignore")
        except Exception as e:
            last = e
            _t.sleep(0.6 * (i + 1))
    raise last


def fetch_flow_history(key, days=None):
    """拉单个标的的资金流历史。返回按日期降序的 list"""
    days = days or FF_CFG.get("history_days", 10)
    url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           f"MoneyFlow.ssl_qsfx_zjlrqs?daima={key}&num={days}")
    try:
        data = json.loads(_fetch(url))
        out = []
        for d in data:
            try:
                out.append({
                    "date": d["opendate"],
                    "net": float(d.get("netamount", 0)),        # 净流入(元)
                    "main": float(d.get("r0_net", 0)),           # 超大单净额(元)
                    "change": float(d.get("changeratio", 0)) * 100,  # 涨跌幅%
                })
            except (ValueError, TypeError):
                continue
        return out
    except Exception as e:
        print(f"  [资金流] {key} 拉取失败: {type(e).__name__} {str(e)[:50]}")
        return []


def calc_trend(hist, window):
    """
    计算趋势：近window日累计 vs 前window日累计
    返回 {"recent": 近N日累计(亿), "previous": 前N日累计(亿), "trend": 增强/减弱/持平, "delta_pct": 变化率}
    """
    if len(hist) < window * 2:
        return None
    recent = sum(d["net"] for d in hist[:window]) / 1e8
    previous = sum(d["net"] for d in hist[window:window*2]) / 1e8
    # 变化率：以绝对值为基准，避免正负号干扰
    base = abs(previous) if abs(previous) > 0.01 else 0.01
    delta_pct = (recent - previous) / base * 100
    up_th = FF_CFG.get("trend_up_pct", 10)
    down_th = FF_CFG.get("trend_down_pct", -10)
    if delta_pct >= up_th:
        trend = "增强"
    elif delta_pct <= down_th:
        trend = "减弱"
    else:
        trend = "持平"
    return {"recent": round(recent, 3), "previous": round(previous, 3),
            "trend": trend, "delta_pct": round(delta_pct, 1)}


# ---------- 成分股相对资金流 ----------

def fetch_all_stock_flow(force=False):
    """拉全市场个股资金流（一次6000条），返回 {symbol: raw_dict}。缓存1小时，force 时强制重拉。"""
    now = time.time()
    if FLOW_CACHE["data"] and not force and now - FLOW_CACHE["ts"] < 3600:
        return FLOW_CACHE["data"]
    url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           "MoneyFlow.ssl_bkzj_ssggzj?page=1&num=6000&sort=r0_net&asc=0&bankuai=&shichang=")
    try:
        raw = json.loads(_fetch(url))
        data = {d["symbol"]: d for d in raw if d.get("symbol")}
        FLOW_CACHE.update(data=data, ts=now)
        print(f"  [个股资金流] 拉取 {len(data)} 只")
        return data
    except Exception as e:
        print(f"  [个股资金流] 拉取失败: {type(e).__name__} {str(e)[:60]}")
        return FLOW_CACHE["data"] or {}


def fetch_members(nodes, force=False):
    """按新浪板块节点拉成分股（含流通市值 nmc，单位万元）。"""
    members = {}
    for node in nodes:
        if not node:
            continue
        cached = _cache_get(MEMBER_CACHE, node, force)
        if cached is not None:
            members.update(cached)
            continue
        url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               f"Market_Center.getHQNodeData?page=1&num=100&sort=symbol&asc=1&node={node}&symbol=&_s_r_a=page")
        try:
            arr = json.loads(_fetch(url))
            m = {d["symbol"]: d for d in arr if d.get("symbol")}
            _cache_set(MEMBER_CACHE, node, m)
            members.update(m)
        except Exception as e:
            stale = (MEMBER_CACHE.get(node) or {}).get("data")
            if stale:
                members.update(stale)  # 拉取失败时降级用旧数据，保证看板可用
            print(f"    [成分股] {node} 拉取失败: {type(e).__name__} {str(e)[:50]}")
    return members


def build_stock_rank(sector_key, flow_map, force=False):
    """计算某板块成分股的相对资金流 TopN。核心=资金强度(主力净额/流通市值×1000‰)。"""
    nodes = SR_CFG.get("nodes", {}).get(sector_key, [])
    if not nodes:
        return None  # 港股等无A股成分股映射
    members = fetch_members(nodes, force=force)
    if not members:
        return None

    scale = SR_CFG.get("intensity_scale", 1000)
    min_amount = SR_CFG.get("min_amount", 0)
    rows = []
    for sym, m in members.items():
        f = flow_map.get(sym)
        if not f:
            continue
        try:
            r0_net = float(f.get("r0_net", 0))     # 主力净额(元)
            net = float(f.get("netamount", 0))     # 净流入(元)
            amount = float(f.get("amount", 0))     # 成交额(元)
            nmc = float(m.get("nmc", 0)) * 1e4     # 流通市值(万元→元)
        except (ValueError, TypeError):
            continue
        if nmc <= 0 or amount < min_amount:
            continue
        rows.append({
            "code": sym,
            "name": m.get("name", ""),
            "price": round(float(m.get("trade", 0) or 0), 2),
            "change": round(float(m.get("changepercent", 0) or 0), 2),
            "main_net": round(r0_net / 1e8, 3),                  # 主力净额(亿)
            "net": round(net / 1e8, 3),                          # 净流入(亿)
            "amount": round(amount / 1e8, 3),                    # 成交额(亿)
            "float_cap": round(nmc / 1e8, 1),                    # 流通市值(亿)
            "intensity": round(r0_net / nmc * scale, 3),         # 资金强度‰（主排序）
            "main_ratio": round(r0_net / amount * 100, 2),       # 主力净占比%
            "turnover": round(float(m.get("turnoverratio", 0) or 0), 2),  # 换手率%
        })
    if not rows:
        return None
    # 主排序：资金强度（相对市值）；强度相同则看主力净占比
    rows.sort(key=lambda x: (x["intensity"], x["main_ratio"]), reverse=True)
    return {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(rows),
        "method": "资金强度=主力净额/流通市值×1000‰（已剔除市值大小影响）",
        "top": rows[:SR_CFG.get("top_n", 10)],
    }


def build(force=False):
    """构建完整资金流看板数据。force=True 时穿透所有内存缓存重新拉取（手动刷新用）。"""
    result = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "新浪资金流",
        "sectors": [],
    }
    # 成分股排名：全市场资金流只拉一次，供所有板块复用
    flow_map = fetch_all_stock_flow(force=force) if SR_CFG.get("enabled") and not os.environ.get("FF_SKIP_STOCKS") else {}

    print(f"[资金流] 开始拉取 {len(SECTORS)} 个板块的资金流历史…")
    for s in SECTORS:
        key = s["key"]
        hist = _cache_get(HISTORY, key, force)
        if hist is None:
            hist = fetch_flow_history(key)
            if hist:
                _cache_set(HISTORY, key, hist)
        if not hist:
            # 缓存可能已过期但重拉失败，降级用上一次成功的数据
            stale = (HISTORY.get(key) or {}).get("data")
            hist = stale or []
        if not hist:
            continue

        today = hist[0]
        d3 = calc_trend(hist, 3)
        d5 = calc_trend(hist, 5)

        # 今日主力（超大单）方向
        main_today = today["main"] / 1e8
        item = {
            "key": key,
            "name": s["name"],
            "date": today["date"],
            "change": round(today["change"], 2),
            "today_net": round(today["net"] / 1e8, 3),    # 今日净流入(亿)
            "today_main": round(main_today, 3),            # 今日主力净流入(亿)
            "d3": d3,
            "d5": d5,
            # 综合趋势：3日和5日都增强→强增强；都减弱→强减弱；否则看5日
            "trend": _combined_trend(d3, d5),
            "history_5d": [
                {"date": h["date"], "net": round(h["net"] / 1e8, 3)}
                for h in hist[:5]
            ],
        }
        # 成分股相对资金流排名（点击板块展开）
        if flow_map:
            try:
                item["stocks"] = build_stock_rank(key, flow_map, force=force)
            except Exception as e:
                print(f"    [个股排名] {s['name']} 失败: {type(e).__name__} {str(e)[:50]}")
                item["stocks"] = None

        result["sectors"].append(item)
        print(f"  {s['name']:<8} 今日净流入{item['today_net']:+.3f}亿 主力{item['today_main']:+.3f}亿 "
              f"3日{item['d3']['trend'] if d3 else '-'} 5日{item['d5']['trend'] if d5 else '-'}")

    # 按今日净流入排序
    result["sectors"].sort(key=lambda x: x["today_net"], reverse=True)

    # 原子写入
    tmp = OUT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    os.replace(tmp, OUT_PATH)
    print(f"[资金流] 完成，{len(result['sectors'])} 个板块已写入 fund_flow.json")
    return result


def _combined_trend(d3, d5):
    """综合3日与5日趋势"""
    t3 = d3["trend"] if d3 else "持平"
    t5 = d5["trend"] if d5 else "持平"
    if t3 == "增强" and t5 == "增强":
        return "持续增强"
    if t3 == "减弱" and t5 == "减弱":
        return "持续减弱"
    if t5 == "增强":
        return "转为增强"
    if t5 == "减弱":
        return "转为减弱"
    return "震荡"


if __name__ == "__main__":
    build()
