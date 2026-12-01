import { buildBoard, type EventBoard, type Incoming } from "./engine";

const UA = "Mozilla/5.0 (compatible; EventDesk/1.0)";
const FRESH_MS = 15_000;
const KEEP_MS = 36 * 60 * 60 * 1000;

const store = new Map<string, Incoming>();
let lastFetch = 0;
let lastSources: string[] = [];
let lastFailed: string[] = [];
let inflight: Promise<void> | null = null;

async function getJson(url: string): Promise<unknown> {
  const response = await fetch(url, {
    headers: { "User-Agent": UA, Accept: "application/json" },
    signal: AbortSignal.timeout(10_000),
  });
  if (!response.ok) throw new Error(String(response.status));
  return response.json();
}

function strip(value: string): string {
  return value
    .replace(/<[^>]+>/g, "")
    .replace(/&nbsp;/g, " ")
    .replace(/&/g, "&")
    .replace(/</g, "<")
    .replace(/>/g, ">")
    .replace(/&#39;|'/g, "'")
    .replace(/"/g, '"')
    .replace(/\s+/g, " ")
    .trim();
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" ? (value as Record<string, unknown>) : null;
}

function sinaTitle(text: string): string {
  const wrapped = text.match(/^【([^】]{4,80})】/);
  if (wrapped) return wrapped[1];
  const cut = text.split(/[。！？]/)[0] ?? text;
  return cut.slice(0, 80);
}

function parseShanghai(text: string): number {
  const match = text.match(/(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?/);
  if (!match) return Date.now();
  return Date.parse(`${match[1]}-${match[2]}-${match[3]}T${match[4]}:${match[5]}:${match[6] ?? "00"}+08:00`);
}

async function fetchWscn(channel: string): Promise<Incoming[]> {
  const data = asRecord(
    await getJson(`https://api-one-wscn.awtmt.com/apiv1/content/lives?channel=${channel}&client=pc&limit=40`),
  );
  const items = asRecord(data?.data)?.items;
  if (!Array.isArray(items)) return [];
  const out: Incoming[] = [];
  for (const raw of items) {
    const item = asRecord(raw);
    if (!item) continue;
    const title = strip(String(item.title || item.content_text || ""));
    const id = item.id;
    const ts = Number(item.display_time);
    if (!title || !id || !Number.isFinite(ts)) continue;
    out.push({
      id: `wscn-${id}`,
      title,
      source: "华尔街见闻",
      url: `https://wallstreetcn.com/live/${id}`,
      publishedAt: ts > 1e12 ? ts : ts * 1000,
    });
  }
  return out;
}

async function fetchSina(): Promise<Incoming[]> {
  const data = asRecord(
    await getJson("https://zhibo.sina.com.cn/api/zhibo/feed?page=1&page_size=40&zhibo_id=152&tag_id=0&dire=f&dpc=1"),
  );
  const feed = asRecord(asRecord(asRecord(data?.result)?.data)?.feed);
  const items = Array.isArray(feed?.list) ? feed.list : [];
  const out: Incoming[] = [];
  for (const raw of items) {
    const item = asRecord(raw);
    if (!item) continue;
    const text = strip(String(item.rich_text || ""));
    const title = sinaTitle(text);
    if (!title || !item.id) continue;
    out.push({
      id: `sina-${item.id}`,
      title,
      source: "新浪快讯",
      url: typeof item.docurl === "string" ? item.docurl : "",
      publishedAt: parseShanghai(String(item.create_time || "")),
    });
  }
  return out;
}

async function fetchCrypto(): Promise<Incoming[]> {
  const data = asRecord(await getJson("https://cryptocurrency.cv/api/bitcoin?limit=20"));
  const articles = Array.isArray(data?.articles) ? data.articles : [];
  const out: Incoming[] = [];
  for (const raw of articles) {
    const item = asRecord(raw);
    if (!item) continue;
    const title = strip(String(item.title || ""));
    const link = typeof item.link === "string" ? item.link : "";
    const publishedAt = Date.parse(String(item.pubDate || ""));
    if (!title || !link || !Number.isFinite(publishedAt)) continue;
    out.push({
      id: `crypto-${link}`,
      title,
      source: "加密媒体",
      url: link,
      publishedAt,
    });
  }
  return out;
}

async function refresh(): Promise<void> {
  const jobs: { name: string; run: () => Promise<Incoming[]> }[] = [
    { name: "华尔街见闻·全球", run: () => fetchWscn("global-channel") },
    { name: "华尔街见闻·A股", run: () => fetchWscn("a-stock-channel") },
    { name: "华尔街见闻·美股", run: () => fetchWscn("us-stock-channel") },
    { name: "新浪快讯", run: () => fetchSina() },
    { name: "加密媒体", run: () => fetchCrypto() },
  ];
  const settled = await Promise.allSettled(jobs.map((job) => job.run()));
  const sources: string[] = [];
  const failed: string[] = [];
  settled.forEach((result, index) => {
    const name = jobs[index].name;
    if (result.status === "fulfilled") {
      if (result.value.length) sources.push(name.replace("华尔街见闻·", "见闻"));
      for (const flash of result.value) store.set(flash.id, flash);
    } else {
      failed.push(name);
    }
  });
  const cutoff = Date.now() - KEEP_MS;
  for (const [id, flash] of store) {
    if (flash.publishedAt < cutoff) store.delete(id);
  }
  lastSources = [...new Set(sources.map((name) => (name.startsWith("见闻") ? "华尔街见闻" : name)))];
  lastFailed = failed;
  lastFetch = Date.now();
}

export async function buildEvents(force: boolean): Promise<EventBoard> {
  if (force || Date.now() - lastFetch > FRESH_MS) {
    inflight ??= refresh().finally(() => {
      inflight = null;
    });
    await inflight;
  }
  return buildBoard([...store.values()], Date.now(), lastSources, lastFailed);
}
