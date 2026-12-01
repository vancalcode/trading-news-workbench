import rules from "./rules.json";

export type LiquidityBand = {
  min: number;
  max: number;
  label: string;
  tone: string;
  meaning: string;
};

export type DimensionDetail = {
  name: string;
  raw: number;
  weight: number;
  weighted: number;
  evidence: string;
};

export type LineScore = {
  id: string;
  name: string;
  score: number;
  label: string;
  tone: string;
  meaning: string;
  details: DimensionDetail[];
  composite?: {
    globalScore: number;
    industryScore: number;
    globalWeight: number;
    industryWeight: number;
  };
};

export type LiquidityBoard = {
  updatedAt: number;
  quotes: Record<string, number>;
  lines: LineScore[];
};

type Rules = typeof rules;
const RULES = rules as Rules;

function interp(value: number, pts: [number, number][]): number {
  if (value <= pts[0][0]) return pts[0][1];
  if (value >= pts[pts.length - 1][0]) return pts[pts.length - 1][1];
  for (let i = 0; i < pts.length - 1; i++) {
    const [x1, y1] = pts[i];
    const [x2, y2] = pts[i + 1];
    if (x1 <= value && value <= x2) {
      const ratio = (value - x1) / (x2 - x1);
      return Math.round(y1 + (y2 - y1) * ratio);
    }
  }
  return 50;
}

function matchScore(text: string, ruleList: { pattern: string; score: number }[]): { score: number; pattern: string } | null {
  for (const r of ruleList) {
    if (new RegExp(r.pattern, "i").test(text)) return { score: r.score, pattern: r.pattern };
  }
  return null;
}

function scoreDimension(dim: any, corpus: string, quotes: Record<string, number>): DimensionDetail {
  const weight = dim.weight as number;
  let raw = (dim.default as number) ?? 50;
  let evidence = "默认值";

  if (dim.type === "dxy" && quotes.dxy != null) {
    raw = interp(quotes.dxy, dim.mapping.points);
    evidence = `DXY=${quotes.dxy.toFixed(2)}`;
  } else if (dim.id === "risk_appetite" && (quotes.nasdaq_chg != null || quotes.sp500_chg != null)) {
    const chg = ((quotes.nasdaq_chg ?? 0) + (quotes.sp500_chg ?? 0)) / 2;
    raw = Math.max(5, Math.min(95, Math.round(50 + chg * 18)));
    evidence = `期货均涨${chg >= 0 ? "+" : ""}${chg.toFixed(2)}%`;
    const hit = matchScore(corpus, dim.rules ?? []);
    if (hit) {
      raw = Math.round(raw * 0.6 + hit.score * 0.4);
      evidence += ` 修正[${hit.pattern}]`;
    }
  } else if (dim.rules) {
    const hit = matchScore(corpus, dim.rules);
    if (hit) {
      raw = hit.score;
      evidence = `消息命中[${hit.pattern}]`;
    } else if (dim.anchor && quotes[dim.anchor.field] != null) {
      raw = interp(quotes[dim.anchor.field], dim.anchor.points);
      evidence = `锚:${dim.anchor.name}=${quotes[dim.anchor.field]}`;
    } else if (quotes.dxy != null) {
      raw = Math.max(20, Math.min(80, Math.round(50 + (104 - quotes.dxy) * 3)));
      evidence = `宏观锚DXY=${quotes.dxy.toFixed(1)}`;
    }
  }

  return {
    name: dim.name,
    raw,
    weight,
    weighted: Math.round(raw * weight),
    evidence,
  };
}

function scoreBlock(block: any, corpus: string, quotes: Record<string, number>): { score: number; details: DimensionDetail[] } {
  const details = (block.dimensions as any[]).map((dim) => scoreDimension(dim, corpus, quotes));
  const total = details.reduce((s, d) => s + d.weighted, 0);
  return { score: Math.round(total / 100), details };
}

function scoreComposite(
  name: "sox" | "btc",
  cfg: any,
  corpus: string,
  quotes: Record<string, number>,
  gaScore: number,
): { score: number; details: DimensionDetail[]; composite: LineScore["composite"] } {
  const dims = (cfg.industry_dimensions ?? cfg.crypto_dimensions) as any[];
  const details = dims.map((dim) => scoreDimension(dim, corpus, quotes));
  const indTotal = details.reduce((s, d) => s + d.weighted, 0);
  const industryScore = Math.round(indTotal / 100);
  const gw = cfg.global_weight as number;
  const iw = (cfg.industry_weight ?? cfg.crypto_weight) as number;
  const score = Math.round(gaScore * gw + industryScore * iw);
  return {
    score,
    details,
    composite: { globalScore: gaScore, industryScore, globalWeight: gw, industryWeight: iw },
  };
}

function getTone(score: number): { label: string; tone: string; meaning: string } {
  for (const band of RULES.scale) {
    if (band.min <= score && score <= band.max) return { label: band.label, tone: band.tone, meaning: band.meaning };
  }
  return { label: "未知", tone: "unknown", meaning: "" };
}

export function buildCorpus(flashes: { title: string; source: string }[]): Record<string, string> {
  const buckets: Record<string, string[]> = { GA: [], A股: [], SOX: [], BTC: [] };
  for (const f of flashes) {
    const t = f.title;
    if (/美联储|FOMC|美元|美债|实际利率|DXY|加息|降息|鸽派|鹰派|缩表/.test(t)) buckets.GA.push(t);
    if (/央行|降准|LPR|社融|M2|两融|北向|沪深|A股|政策利率/.test(t)) buckets["A股"].push(t);
    if (/半导体|芯片|英伟达|美光|台积电|HBM|费城半导体|SOX|先进封装/.test(t)) buckets.SOX.push(t);
    if (/比特币|BTC|ETF|稳定币|USDT|USDC|链上|矿工|爆仓/.test(t)) buckets.BTC.push(t);
  }
  return Object.fromEntries(Object.entries(buckets).map(([k, v]) => [k, v.join(" ")]));
}

export async function fetchQuotes(): Promise<Record<string, number>> {
  const codes = "DINIW,fx_susdcnh,hf_CL,hf_GC,hf_ES,hf_NQ";
  const url = `https://hq.sinajs.cn/list=${codes}`;
  const out: Record<string, number> = {};
  try {
    const res = await fetch(url, { headers: { "User-Agent": "Mozilla/5.0", Referer: "https://finance.sina.com.cn/" } });
    const raw = await res.text();
    for (const line of raw.split(";")) {
      if (line.includes("hq_str_DINIW=")) {
        const v = line.split('"')[1]?.split(",") ?? [];
        if (v[1]) out.dxy = parseFloat(v[1]);
      } else if (line.includes("hq_str_fx_susdcnh=")) {
        const v = line.split('"')[1]?.split(",") ?? [];
        if (v[1]) out.usdcnh = parseFloat(v[1]);
      } else if (line.includes("hq_str_hf_ES=")) {
        const v = line.split('"')[1]?.split(",") ?? [];
        if (v[0] && v[8]) {
          const cur = parseFloat(v[0]);
          const prev = parseFloat(v[8]);
          out.sp500_fut = cur;
          out.sp500_chg = prev ? Math.round(((cur - prev) / prev) * 10000) / 100 : 0;
        }
      } else if (line.includes("hq_str_hf_NQ=")) {
        const v = line.split('"')[1]?.split(",") ?? [];
        if (v[0] && v[8]) {
          const cur = parseFloat(v[0]);
          const prev = parseFloat(v[8]);
          out.nasdaq_fut = cur;
          out.nasdaq_chg = prev ? Math.round(((cur - prev) / prev) * 10000) / 100 : 0;
        }
      }
    }
  } catch {
    /* ignore */
  }
  return out;
}

export function buildLiquidity(flashes: { title: string; source: string }[], quotes: Record<string, number>): LiquidityBoard {
  const corpus = buildCorpus(flashes);

  const ga = scoreBlock(RULES.global_base, corpus.GA, quotes);
  const aShare = scoreBlock(RULES.a_share, corpus["A股"], quotes);
  const sox = scoreComposite("sox", RULES.sox, corpus.SOX, quotes, ga.score);
  const btc = scoreComposite("btc", RULES.btc, corpus.BTC, quotes, ga.score);

  const makeLine = (id: string, name: string, score: number, details: DimensionDetail[], composite?: LineScore["composite"]): LineScore => {
    const tone = getTone(score);
    return { id, name, score, label: tone.label, tone: tone.tone, meaning: tone.meaning, details, composite };
  };

  return {
    updatedAt: Date.now(),
    quotes,
    lines: [
      makeLine("ga", "全球基准 GA", ga.score, ga.details),
      makeLine("ashare", "A股", aShare.score, aShare.details),
      makeLine("sox", "半导体 SOX", sox.score, sox.details, sox.composite),
      makeLine("btc", "BTC", btc.score, btc.details, btc.composite),
    ],
  };
}
