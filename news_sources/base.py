#!/usr/bin/env python3
"""新闻源描述：市场归属与抓取函数绑定在一起，pipeline 不再按来源名硬编码。"""
from dataclasses import dataclass
from typing import Callable, Dict, List


@dataclass
class NewsSource:
    id: str                    # 稳定标识：cn_wallstreetcn / crypto_rss / us_placeholder ...
    label: str                 # 展示名（写入 news.json 的 source_status）
    market_id: str             # cn / crypto / us / fx / futures，与 markets/ 适配器 id 对齐
    fetch: Callable[[], List[Dict]]
    enabled: bool = True       # False = 仅占位，不参与本轮抓取
