#!/usr/bin/env python3
"""
板块资金流看板数据模块

数据源：新浪资金流历史接口（vip.stock.finance.sina.com.cn）
字段：netamount=净流入(元)，r0_net=超大单净额(主力资金)

输出 fund_flow.json：
  - 每个板块当日净流入、超大单净流入
  - 近3日/近5日累计净流入
  - 趋势：近3日 vs 前3日、近5日 vs 前5日，判断增强/减弱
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
OUT_PATH = os.path.join(BASE, "fund_flow.json")
HISTORY = {}  # 内存缓存 {key: [day records]}


def _fetch(url, retries=3):
    import time as _t
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Referer": "https://finance.sina.com.cn/",
            })
            with urllib.request.urlopen(req, timeout=12) as r:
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


def build():
    """构建完整资金流看板数据"""
    result = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "新浪资金流",
        "sectors": [],
    }
    print(f"[资金流] 开始拉取 {len(SECTORS)} 个板块的资金流历史…")
    for s in SECTORS:
        key = s["key"]
        hist = HISTORY.get(key)
        if not hist:
            hist = fetch_flow_history(key)
            if hist:
                HISTORY[key] = hist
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
