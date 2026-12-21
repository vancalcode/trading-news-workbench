#!/usr/bin/env python3
"""
资金流动性评分引擎（1-100分，100=极其宽松）

四条线：
  GA 全球美元流动性基准 = 美联储政策30 + 实际利率25 + DXY20 + SOFR15 + 风险偏好10
  A股 = 央行30 + 社融/M2 20 + 成交20 + 两融ETF 20 + 风险偏好10
  SOX = GA×50% + 产业(资本开支20 + 资金流20 + HBM景气10)×50%
  BTC = GA×40% + 加密(ETF流25 + 稳定币20 + 链上15)×60%

数据流：读 news.json 的消息 + 新浪行情 -> 算分 -> 写回 news.json 的 liquidity 字段
"""
import json
import os
import re
import urllib.request
from datetime import datetime

import runlog

BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, "liquidity_rules.json"), "r", encoding="utf-8") as f:
    RULES = json.load(f)

NEWS_PATH = os.path.join(BASE, "news.json")


def load_news():
    """每次调用都从磁盘重读，避免模块级快照导致评分永远用启动那一刻的旧消息。"""
    try:
        with open(NEWS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"messages": []}

UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"}


# ---------- 数据获取 ----------

def fetch_market_quotes():
    """从新浪拉硬行情：DXY、USD/CNH、原油、黄金、标普期货、纳指期货"""
    codes = "DINIW,fx_susdcnh,hf_CL,hf_GC,hf_ES,hf_NQ"
    url = "https://hq.sinajs.cn/list=" + codes
    out = {}
    try:
        req = urllib.request.Request(url, headers=UA)
        raw = urllib.request.urlopen(req, timeout=10).read().decode("gbk", errors="ignore")
        for line in raw.split(";"):
            if "hq_str_DINIW=" in line:
                v = line.split('"')[1].split(",") if '"' in line else []
                if len(v) > 1:
                    out["dxy"] = float(v[1])
            elif "hq_str_fx_susdcnh=" in line:
                v = line.split('"')[1].split(",") if '"' in line else []
                if len(v) > 1:
                    out["usdcnh"] = float(v[1])
            elif "hq_str_hf_CL=" in line:
                v = line.split('"')[1].split(",") if '"' in line else []
                if len(v) > 0:
                    out["oil"] = float(v[0])
            elif "hq_str_hf_GC=" in line:
                v = line.split('"')[1].split(",") if '"' in line else []
                if len(v) > 0:
                    out["gold"] = float(v[0])
            elif "hq_str_hf_ES=" in line:
                v = line.split('"')[1].split(",") if '"' in line else []
                if len(v) > 8:
                    cur, prev = float(v[0]), float(v[8])  # 当前价, 昨结
                    out["sp500_fut"] = cur
                    out["sp500_chg"] = round((cur - prev) / prev * 100, 2) if prev else 0
            elif "hq_str_hf_NQ=" in line:
                v = line.split('"')[1].split(",") if '"' in line else []
                if len(v) > 8:
                    cur, prev = float(v[0]), float(v[8])
                    out["nasdaq_fut"] = cur
                    out["nasdaq_chg"] = round((cur - prev) / prev * 100, 2) if prev else 0
    except Exception as e:
        print(f"  [行情] 跳过: {type(e).__name__} {str(e)[:50]}")
    return out


def build_corpus(messages):
    """按市场分语料，避免海外央行消息串味到A股。返回 {market: text}"""
    corpus = {"GA": [], "A股": [], "SOX": [], "BTC": []}
    for m in messages:
        text = m.get("title", "") + " " + m.get("desc", "")
        mkts = m.get("markets", [])
        if "全球宏观" in mkts:
            corpus["GA"].append(text)
        if "A股" in mkts:
            corpus["A股"].append(text)
        if "半导体" in mkts:
            corpus["SOX"].append(text)
        if "BTC" in mkts:
            corpus["BTC"].append(text)
    return {k: " ".join(v) for k, v in corpus.items()}


# ---------- 评分逻辑 ----------

def match_score(text, rules):
    """按 rules 里的 pattern 顺序匹配，返回第一个命中的 score；否则 default"""
    for r in rules:
        if re.search(r["pattern"], text, re.I):
            return r["score"], r["pattern"]
    return None, None


def _interp(value, pts):
    """在 [[x,y],...] 之间线性插值"""
    if value <= pts[0][0]:
        return pts[0][1]
    if value >= pts[-1][0]:
        return pts[-1][1]
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        if x1 <= value <= x2:
            ratio = (value - x1) / (x2 - x1)
            return round(y1 + (y2 - y1) * ratio)
    return 50


def dxy_score(dxy, mapping):
    """DXY 越低越宽松。在 points 之间线性插值"""
    return _interp(dxy, mapping["points"])


def anchor_score(value, points):
    """通用锚插值"""
    return _interp(value, points)


def score_dimension(dim, corpus, quotes):
    """给单个维度打分，返回 (加权分, 明细)"""
    weight = dim["weight"]
    src = dim.get("source", "")
    raw_score = dim.get("default", 50)
    evidence = "默认值"

    # 硬行情 DXY
    if dim.get("type") == "dxy" and "dxy" in quotes:
        raw_score = dxy_score(quotes["dxy"], dim["mapping"])
        evidence = f"DXY={quotes['dxy']:.2f}"

    # 风险偏好：用期货涨跌幅定锚，消息命中做修正
    elif dim.get("id") == "risk_appetite" and ("nasdaq_chg" in quotes or "sp500_chg" in quotes):
        nq = quotes.get("nasdaq_chg", 0)
        es = quotes.get("sp500_chg", 0)
        chg = (nq + es) / 2
        # 涨跌映射：+2%=85, +1%=70, 0%=50, -1%=30, -2%=15
        raw_score = max(5, min(95, round(50 + chg * 18)))
        evidence = f"期货均涨{chg:+.2f}%"
        s, p = match_score(corpus, dim.get("rules", []))
        if s is not None:
            raw_score = round(raw_score * 0.6 + s * 0.4)  # 消息修正40%
            evidence += f" 修正[{p}]"

    # 消息规则匹配（有锚时以锚为基础修正）
    elif "规则" in src or "消息" in src or dim.get("rules"):
        s, p = match_score(corpus, dim.get("rules", []))
        if s is not None:
            raw_score, evidence = s, f"消息命中[{p}]"
        elif dim.get("anchor"):
            # 无消息命中时用硬数据锚，避免长期卡在50
            anchor = dim["anchor"]
            basis = quotes.get(anchor["field"])
            if basis is not None:
                raw_score = anchor_score(basis, anchor["points"])
                evidence = f"锚:{anchor['name']}={basis}"
        else:
            # 通用弱锚：DXY高->紧，低->松（所有未命中的消息维度共用宏观背景）
            dxy = quotes.get("dxy")
            if dxy:
                raw_score = max(20, min(80, round(50 + (104 - dxy) * 3)))
                evidence = f"宏观锚DXY={dxy:.1f}"

    return raw_score * weight, {
        "name": dim["name"], "raw": raw_score, "weight": weight,
        "weighted": round(raw_score * weight), "evidence": evidence
    }


def score_block(block, corpus, quotes):
    """给一个区块打分。block 里的 _corpus_key 指定用哪份语料"""
    key = block.get("_corpus_key", "GA")
    text = corpus.get(key, "")
    # A股央行政策：剔除海外央行表态（日本/澳洲/美联储等）
    if key == "A股":
        text = re.sub(r"[^。；;]*(日本央行|澳洲联储|美联储|欧洲央行|英国央行)[^。；;]*[。；;]?", "", text)
    total = 0
    details = []
    for dim in block["dimensions"]:
        w, detail = score_dimension(dim, text, quotes)
        total += w
        details.append(detail)
    return round(total / 100), details


def score_composite(name, cfg, corpus, quotes, ga_score):
    """SOX / BTC 组合分。产业/加密维度用各自市场语料"""
    key = "SOX" if name == "sox" else "BTC"
    text = corpus.get(key, "")
    gw = cfg["global_weight"]
    iw = cfg.get("industry_weight", cfg.get("crypto_weight"))
    ind_total = 0
    details = []
    dims = cfg.get("industry_dimensions") or cfg.get("crypto_dimensions")
    for dim in dims:
        w, detail = score_dimension(dim, text, quotes)
        ind_total += w
        details.append(detail)
    ind_score = round(ind_total / 100)
    final = round(ga_score * gw + ind_score * iw)
    return final, {"industry_score": ind_score, "global_score": ga_score, "global_weight": gw, "industry_weight": iw, "details": details}


def format_refresh_text(calc_time, mode):
    """把时间格式化成中文提示：26年11月22号下午两点 手动刷新"""
    dt = datetime.strptime(calc_time, "%Y-%m-%d %H:%M:%S")
    # 中文数字小时
    cn_num = {0:"十二",1:"一",2:"两",3:"三",4:"四",5:"五",6:"六",7:"七",8:"八",9:"九",10:"十",11:"十一",12:"十二",13:"一",14:"两",15:"三",16:"四",17:"五",18:"六",19:"七",20:"八",21:"九",22:"十",23:"十一"}
    hour = dt.hour
    period = "凌晨" if hour < 6 else ("上午" if hour < 12 else ("下午" if hour < 18 else "晚上"))
    h12 = hour if hour <= 12 else hour - 12
    if h12 == 0:
        h12 = 12
    hour_cn = cn_num.get(h12, str(h12))
    minute = dt.minute
    minute_str = f"{minute}分" if minute else "整"
    return f"{dt.year%100:02d}年{dt.month}月{dt.day}号{period}{hour_cn}点{minute_str} {mode}刷新"


def get_tone(score):
    for band in RULES["scale"]:
        if band["min"] <= score <= band["max"]:
            return band["label"], band["tone"], band["meaning"]
    return "未知", "unknown", ""


HISTORY_PATH = os.path.join(BASE, "liquidity_history.json")
MAX_HISTORY = 180  # 保留最近180个12小时点（约90天）


def load_history():
    try:
        with open(HISTORY_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save_history_point(scores, calc_time):
    """按半天槽位（00:00 / 12:00 两个槽位）存档：同一槽位覆盖，否则追加。
    仅在评分实际执行时（手动刷新 / 手动触发）写入，不再由后台定时任务驱动。"""
    history = load_history()
    dt = datetime.strptime(calc_time, "%Y-%m-%d %H:%M:%S")
    slot = "00" if dt.hour < 12 else "12"
    slot_key = f"{dt.strftime('%Y-%m-%d')} {slot}"
    period = "上午" if slot == "00" else "下午"
    point = {
        "slot": slot_key,
        "date": f"{dt.strftime('%y年%m月%d号')}{period}",
        **scores,   # GA/A股/SOX/BTC
    }
    # 同一槽位覆盖，否则追加
    replaced = False
    for i, h in enumerate(history):
        if h.get("slot") == slot_key:
            history[i] = point
            replaced = True
            break
    if not replaced:
        history.append(point)
    history = history[-MAX_HISTORY:]
    tmp = HISTORY_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)
    os.replace(tmp, HISTORY_PATH)
    return history, replaced


def main(refresh_mode="自动", news=None):
    """流动性评分入口（外层记录运行日志，逻辑在 _main）。"""
    with runlog.trace("liquidity", "score",
                      trigger="manual" if refresh_mode == "手动" else "auto",
                      input={"refresh_mode": refresh_mode, "has_news": news is not None}) as t:
        result = _main(refresh_mode=refresh_mode, news=news)
        lines = result.get("lines") or {}
        t.set_output({
            "calculated_at": result.get("calculated_at"),
            "scores": {k: (lines.get(k) or {}).get("score") for k in ("GA", "A股", "SOX", "BTC")},
            "labels": {k: (lines.get(k) or {}).get("label") for k in ("GA", "A股", "SOX", "BTC")},
            "history_points": len(result.get("history") or []),
            "quotes": bool(result.get("quotes")),
        })
        return result


def _main(refresh_mode="自动", news=None):
    """refresh_mode: 自动 / 手动。记录到 news.json 供前端显示刷新提示。
    news: 可选，直接传入已抓取的最新消息数据；不传则从磁盘重读。"""
    quotes = fetch_market_quotes()
    print("行情:", quotes if quotes else "无（全用消息推断）")

    payload = news if news is not None else load_news()
    corpus = build_corpus(payload.get("messages", []))

    # GA 全球基准
    ga, ga_details = score_block(RULES["global_base"], corpus, quotes)
    # A股
    cn, cn_details = score_block(RULES["a_share"], corpus, quotes)
    # SOX = GA50% + 产业50%
    sox, sox_meta = score_composite("sox", RULES["sox"], corpus, quotes, ga)
    # BTC = GA40% + 加密60%
    btc, btc_meta = score_composite("btc", RULES["btc"], corpus, quotes, ga)

    lines = {}
    for key, score, meta in [
        ("GA", ga, {"details": ga_details}),
        ("A股", cn, {"details": cn_details}),
        ("SOX", sox, sox_meta),
        ("BTC", btc, btc_meta),
    ]:
        label, tone, meaning = get_tone(score)
        lines[key] = {
            "score": score, "label": label, "tone": tone, "meaning": meaning,
            **meta
        }

    calc_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    scores = {k: lines[k]["score"] for k in ["GA", "A股", "SOX", "BTC"]}
    history, replaced = save_history_point(scores, calc_time)
    print(f"历史存档: {'更新' if replaced else '新增'}12小时点 {scores}, 共{len(history)}个点")

    result = {
        "calculated_at": calc_time,
        "quotes": quotes,
        "lines": lines,
        "history": history,
    }
    payload["liquidity"] = result
    # 刷新记录：时间 + 方式（手动/自动），供前端显示"26年12月1号下午2点 手动刷新"
    payload["refresh_info"] = {
        "time": calc_time,
        "mode": refresh_mode,
        "text": format_refresh_text(calc_time, refresh_mode),
    }

    tmp = NEWS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, NEWS_PATH)

    print("\n=== 流动性评分 ===")
    for key in ["GA", "A股", "SOX", "BTC"]:
        d = lines[key]
        print(f"  {key:<4} {d['score']:>3}分  {d['label']:<6} ({d['tone']})")
    print("\n维度明细：")
    for key in ["GA", "A股", "SOX", "BTC"]:
        print(f"  [{key}]")
        for det in lines[key]["details"]:
            print(f"     {det['name']:<12} 原始{det['raw']:>3} ×{det['weight']:>2} = {det['weighted']:>3}  <- {det['evidence'][:40]}")
    return result


if __name__ == "__main__":
    main()
