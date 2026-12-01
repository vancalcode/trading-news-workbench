export type Market = "A股" | "半导体" | "宏观" | "BTC";
export type Dir = "up" | "down" | "flat";
export type Level = "S" | "A";
export type Stance = "判断" | "先放着";

export type Incoming = {
  id: string;
  title: string;
  source: string;
  url: string;
  publishedAt: number;
};

export type MarketView = {
  market: Market;
  dir: Dir;
  note: string;
};

export type TradeEvent = {
  id: string;
  title: string;
  level: Level;
  stance: Stance;
  kind: string;
  signal: string;
  whyOne: string;
  whyLevel: string;
  markets: MarketView[];
  firstAt: number;
  lastAt: number;
  flashes: Incoming[];
};

export type SideItem = {
  id: string;
  title: string;
  source: string;
  url: string;
  publishedAt: number;
};

export type SideGroup = {
  reason: string;
  count: number;
  items: SideItem[];
};

export type EventBoard = {
  updatedAt: number;
  scanned: number;
  collapsed: number;
  sidelined: number;
  sources: string[];
  failedSources: string[];
  events: TradeEvent[];
  side: SideGroup[];
};

type Spec = {
  id: string;
  kind: string;
  level: Level;
  stance: Stance;
  signal: string;
  whyLevel: string;
  title: (items: Incoming[]) => string;
  markets: (items: Incoming[]) => MarketView[];
};

const CORE = ["英伟达", "美光", "台积电", "阿斯麦", "中芯", "北方华创", "比亚迪", "蔚来", "特斯拉", "华为", "博通"];

function bestTitle(items: Incoming[]): string {
  return [...items].sort((a, b) => rank(b.title) - rank(a.title))[0]?.title ?? "";
}

function rank(title: string): number {
  let score = Math.min(title.length, 40);
  if (/\d/.test(title)) score += 6;
  if (title.length > 52) score -= 8;
  return score;
}

function dirWord(text: string, up: RegExp, down: RegExp): Dir {
  const rose = up.test(text);
  const fell = down.test(text);
  if (rose && !fell) return "up";
  if (fell && !rose) return "down";
  return "flat";
}

function joined(items: Incoming[]): string {
  return items.map((item) => item.title).join(" ");
}

function company(title: string): string | null {
  return CORE.find((name) => title.includes(name)) ?? null;
}

function shanghaiDay(ts: number): string {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(new Date(ts));
}

function excluded(title: string): string | null {
  if (/\*ST|(^|[^A-Za-z])ST[\u4e00-\u9fa5]/.test(title)) return "风险警示公司的日常公告";
  if (/暂无|消息不实|传闻不实|辟谣|没有.{0,8}计划|收入规模较小/.test(title)) return "澄清或否认，事情没有发生";
  if (/有投资者|提问|吗？|吗\?/.test(title)) return "投资者问答";
  if (/招聘|人才岗位/.test(title)) return "招聘，不是经营事件";
  return null;
}

function sideReason(title: string): string {
  return (
    excluded(title) ??
    (/(组阁|会谈|武官|选举|议会|国务委员|化妆费|以色列)/.test(title) ? "政治外事，没有打到交易线上" : null) ??
    (/算力|芯片|半导体|盘前|涨幅/.test(title) ? "单一公司或价格跳动，没有单列" : null) ??
    (/[\u4e00-\u9fa5]/.test(title) ? "和 A股、半导体、BTC 这三条线无关" : "加密评论，不是交易快讯")
  );
}

function specFor(title: string): Spec | null {
  if (excluded(title)) return null;

  if (/降准|下调.{0,8}存款准备金/.test(title)) {
    return shock("pboc-rrr", "政策", "降准", "A股", "up", "存款准备金下降，A股流动性放松。");
  }
  if (/LPR.{0,8}下调|下调.{0,8}LPR|政策利率下调|央行.{0,6}降息/.test(title)) {
    return shock("pboc-cut", "政策", "降息", "A股", "up", "政策利率下调，是仓位级的宽松。");
  }
  if (/美联储.{0,16}(降息|加息)|FOMC.{0,10}(降息|加息|维持利率)/.test(title)) {
    const easing = /降息/.test(title) && !/加息/.test(title);
    return shock("fed", "政策", "美联储决议", "宏观", easing ? "up" : "down", "利率决议会改全球风险资产的定价。");
  }
  if (/出口管制|实体清单|断供|光刻机禁令/.test(title)) {
    return {
      id: "export-control",
      kind: "政策",
      level: "S",
      stance: "判断",
      signal: "出口管制",
      whyLevel: "管制和断供会改半导体仓位，所以是 S，不是普通产业新闻。",
      title: (items) => (items.length === 1 ? items[0].title : `出口管制出现 ${items.length} 条，先当成同一轮`),
      markets: (items) => {
        const text = joined(items);
        const domestic = /国产|替代|设备|中芯|北方华创/.test(text);
        return [
          { market: "半导体", dir: "down", note: "供应受限" },
          { market: "A股", dir: domestic ? "up" : "flat", note: domestic ? "国产替代方向相反" : "没有明确落到国产替代" },
        ];
      },
    };
  }
  if (/稳定币脱锚|交易所被黑|现货比特币ETF获批|比特币ETF获批/.test(title)) {
    return shock("btc-shock", "加密", "加密冲击", "BTC", /脱锚|被黑/.test(title) ? "down" : "up", "获批、脱锚、被盗会直接改 BTC 仓位。");
  }
  if (/熔断/.test(title)) {
    return shock("halt", "资金", "熔断", "宏观", "down", "交易机制中断，先处理风险，不讨论方向。");
  }

  if (/美光/.test(title) && /投资|资本开支|建厂|减产|涨价/.test(title)) {
    return {
      id: "micron-capex",
      kind: "产业",
      level: "A",
      stance: "判断",
      signal: "存储资本开支",
      whyLevel: "有金额的资本开支要评估，但还不是管制或财报暴雷，所以停在 A。",
      title: (items) => (items.length === 1 ? items[0].title : `美光资本开支，${items.length} 条在说同一笔投资`),
      markets: () => [{ market: "半导体", dir: "up", note: "存储供给和资本开支，偏产业不是偏情绪" }],
    };
  }

  if (/霍尔木兹|油轮.{0,6}(触雷|遇袭|爆炸)|海峡.{0,8}(封锁|遇袭)/.test(title)) {
    return {
      id: "hormuz",
      kind: "地缘",
      level: "A",
      stance: "判断",
      signal: "原油供应",
      whyLevel: "航道受袭会碰到油和风险偏好，但还没到全面冲突，所以是 A 不是 S。",
      title: (items) => bestTitle(items),
      markets: () => [{ market: "宏观", dir: "down", note: "供给冲击，风险偏好承压" }],
    };
  }

  if (/国债收益率|美债收益率|实际利率/.test(title)) {
    return {
      id: "yields",
      kind: "资金",
      level: "A",
      stance: "判断",
      signal: "利率",
      whyLevel: "利率在动就要看。几个基点的单日波动先放 A，不升成流动性冲击。",
      title: (items) => {
        const text = joined(items);
        const places = ["美国", "德国", "英国", "日本"].filter((place) => text.includes(place));
        if (items.length > 1 && places.length > 1) return `${places.join("、")}国债收益率同一天在动`;
        return bestTitle(items);
      },
      markets: (items) => {
        const dir = dirWord(joined(items), /上行|上升|走高/, /下行|下降|回落/);
        const financial: Dir = dir === "up" ? "down" : dir === "down" ? "up" : "flat";
        return [{ market: "宏观", dir: financial, note: financial === "down" ? "收益率上行，金融条件变紧" : financial === "up" ? "收益率下行，金融条件放松" : "方向还混着" }];
      },
    };
  }

  if (/(销量|交付|销售)/.test(title) && /(汽车|新能源|比亚迪|长城|奇瑞|江铃|特斯拉)/.test(title)) {
    return {
      id: "auto-sales",
      kind: "产业",
      level: "A",
      stance: "判断",
      signal: "汽车销量",
      whyLevel: "月度销量是产业数据，要看结构。不是单一政策，不升 S。",
      title: (items) => {
        const month = joined(items).match(/(\d{1,2})月/)?.[1];
        return `${month ?? "本"}月车企销量放在一起看`;
      },
      markets: (items) => {
        const dir = dirWord(joined(items), /同比增长|同比增|增长/, /同比降|同比下滑|下降/);
        return [{ market: "A股", dir, note: dir === "flat" ? "有增有降，不能打成一个方向" : "按同比增减看方向" }];
      },
    };
  }

  if (/解除|终止|取消/.test(title) && /合同|订单/.test(title)) {
    return {
      id: "contract-cancel",
      kind: "公司",
      level: "A",
      stance: "判断",
      signal: "合同解除",
      whyLevel: "订单没了是真实事件。只影响相关链条，不升成全市场的 S。",
      title: (items) => (items.length === 1 ? items[0].title : `采购合同被解除，${items.length} 条是同一件事`),
      markets: (items) => {
        const semi = /算力|服务器|芯片|半导体/.test(joined(items));
        return [{ market: semi ? "半导体" : "A股", dir: "down", note: "订单落空" }];
      },
    };
  }

  if (/DeepSeek|升腾|国产算力/.test(title)) {
    return {
      id: "ascend",
      kind: "产业",
      level: "A",
      stance: "判断",
      signal: "国产算力",
      whyLevel: "国产算力有具体动作就值得看。它不是全球半导体订单，也不升 S。",
      title: (items) => (items.length === 1 ? items[0].title : `国产算力，${items.length} 条收成一件`),
      markets: () => [
        { market: "A股", dir: "up", note: "国产线" },
        { market: "半导体", dir: "flat", note: "不直接等于费城半导体的订单" },
      ],
    };
  }

  if (/商务部|关税/.test(title) && /美国|答记者问|反制|制裁/.test(title)) {
    return {
      id: "mofcom",
      kind: "政策",
      level: "A",
      stance: "先放着",
      signal: "官方表态",
      whyLevel: "发言人表态先记账。没有新措施、没有税率，就先不用动。",
      title: (items) => bestTitle(items),
      markets: () => [{ market: "宏观", dir: "flat", note: "表态，还不是措施" }],
    };
  }

  if (/(空袭|导弹袭击|无人机袭击)/.test(title) && /(乌克兰|基辅|俄罗斯|以色列|伊朗)/.test(title)) {
    return {
      id: "ongoing-strike",
      kind: "地缘",
      level: "A",
      stance: "先放着",
      signal: "持续冲突",
      whyLevel: "旧冲突里的一次空袭，通常不是新的定价机制。先收成一件，不进判断列。",
      title: (items) => bestTitle(items),
      markets: () => [{ market: "宏观", dir: "down", note: "风险偏好，权重低于新的供给冲击" }],
    };
  }

  if (/营收|净利润|净利/.test(title) && /同比|环比/.test(title)) {
    const name = company(title);
    if (name) {
      return {
        id: `earn:${name}`,
        kind: "公司",
        level: "A",
        stance: "判断",
        signal: `${name}财报`,
        whyLevel: "这是一家公司的业绩，不和行业总量并在一起，也不升成市场级。",
        title: (items) => bestTitle(items),
        markets: (items) => {
          const dir = dirWord(joined(items), /同比增长|同比增|增长|超预期/, /同比降|下滑|不及预期|亏损/);
          return [{ market: /英伟达|美光|台积电|阿斯麦|博通/.test(name) ? "半导体" : "A股", dir, note: "只代表这一家" }];
        },
      };
    }
  }

  if (/英伟达/.test(title)) {
    if (/盘前|涨幅|涨超|跌超/.test(title) && !/推出|发布|宣布|合作|开源|财报|营收/.test(title)) return null;
    return {
      id: "nvda-launch",
      kind: "产业",
      level: "A",
      stance: "先放着",
      signal: "英伟达发布",
      whyLevel: "同一轮发布会收成一件。产品发布和合作不是改仓位的冲击，所以先放着。",
      title: (items) => (items.length === 1 ? items[0].title : `英伟达同一轮放出 ${items.length} 条发布和合作`),
      markets: () => [{ market: "半导体", dir: "up", note: "情绪偏多，不是新订单" }],
    };
  }

  if (/(比特币|BTC)/i.test(title) && /(ETF|净流入|净流出|爆仓|清算)/.test(title)) {
    return {
      id: "btc-flow",
      kind: "加密",
      level: "A",
      stance: "判断",
      signal: "BTC资金",
      whyLevel: "资金流向要看。没有获批、脱锚、被盗这种冲击，就不升 S。",
      title: (items) => bestTitle(items),
      markets: (items) => {
        const dir = dirWord(joined(items), /净流入|获批/, /净流出|爆仓|清算/);
        return [{ market: "BTC", dir, note: "只看资金方向" }];
      },
    };
  }

  return null;
}

function shock(id: string, kind: string, signal: string, market: Market, dir: Dir, note: string): Spec {
  return {
    id,
    kind,
    level: "S",
    stance: "判断",
    signal,
    whyLevel: "S 只留给会改仓位的冲击。这一条属于这类。",
    title: (items) => (items.length === 1 ? items[0].title : `${signal}，${items.length} 条是同一件事`),
    markets: () => [{ market, dir, note }],
  };
}

function whyOne(spec: Spec, items: Incoming[]): string {
  const sources = [...new Set(items.map((item) => item.source))].join("、");
  if (items.length === 1) {
    return `目前只有一条，来自${sources}，信号是「${spec.signal}」。没有别的快讯能并进来，就单独成卡。`;
  }
  return `${items.length} 条都是「${spec.signal}」，来自${sources}。收成一件之后，主列表不再把它们排成 ${items.length} 条。`;
}

export function buildBoard(
  flashes: Incoming[],
  now: number,
  sources: string[],
  failedSources: string[],
): EventBoard {
  const seen = new Set<string>();
  const unique: Incoming[] = [];
  let duplicates = 0;
  for (const flash of flashes) {
    const key = flash.title.replace(/[^\u4e00-\u9fa5A-Za-z0-9%]/g, "").toLowerCase();
    if (!key) continue;
    if (seen.has(key)) {
      duplicates += 1;
      continue;
    }
    seen.add(key);
    unique.push(flash);
  }

  const buckets = new Map<string, { spec: Spec; items: Incoming[] }>();
  const sideCount = new Map<string, { count: number; items: SideItem[] }>();
  let sidelined = 0;

  for (const flash of unique) {
    const title = flash.title.trim();
    if (!title) continue;
    const spec = specFor(title);
    if (!spec) {
      sidelined += 1;
      const reason = sideReason(title);
      const group = sideCount.get(reason) ?? { count: 0, items: [] };
      group.count += 1;
      group.items.push({
        id: flash.id,
        title,
        source: flash.source,
        url: flash.url,
        publishedAt: flash.publishedAt,
      });
      sideCount.set(reason, group);
      continue;
    }
    const key = `${shanghaiDay(flash.publishedAt)}|${spec.id}`;
    const found = buckets.get(key);
    if (found) found.items.push(flash);
    else buckets.set(key, { spec, items: [flash] });
  }

  const events = [...buckets.values()].map(({ spec, items }) => {
    const ordered = [...items].sort((a, b) => b.publishedAt - a.publishedAt);
    return {
      id: `${shanghaiDay(ordered[0].publishedAt)}|${spec.id}`,
      title: spec.title(ordered),
      level: spec.level,
      stance: spec.stance,
      kind: spec.kind,
      signal: spec.signal,
      whyOne: whyOne(spec, ordered),
      whyLevel: spec.whyLevel,
      markets: spec.markets(ordered),
      firstAt: Math.min(...ordered.map((item) => item.publishedAt)),
      lastAt: Math.max(...ordered.map((item) => item.publishedAt)),
      flashes: ordered,
    };
  });

  events.sort((a, b) => {
    if (a.stance !== b.stance) return a.stance === "判断" ? -1 : 1;
    if (a.level !== b.level) return a.level === "S" ? -1 : 1;
    return b.lastAt - a.lastAt;
  });

  const collapsed = duplicates + events.reduce((sum, event) => sum + Math.max(0, event.flashes.length - 1), 0);
  const side = [...sideCount.entries()]
    .map(([reason, group]) => ({
      reason,
      count: group.count,
      items: [...group.items].sort((a, b) => b.publishedAt - a.publishedAt),
    }))
    .sort((a, b) => b.count - a.count);

  return {
    updatedAt: now,
    scanned: flashes.length,
    collapsed,
    sidelined,
    sources,
    failedSources,
    events,
    side,
  };
}
