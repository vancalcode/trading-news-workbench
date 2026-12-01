import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronDown, ExternalLink, RefreshCw, Search, X } from "lucide-react";
import { useMemo, useState } from "react";
import { LiquidityPanel } from "@/components/liquidity/liquidity-panel";
import { getEvents } from "@/lib/events/events.functions";
import type { Dir, EventBoard, SideItem, Stance, TradeEvent } from "@/lib/events/engine";

const FILTERS = ["全部", "宏观", "半导体", "A股", "BTC"] as const;
type Filter = (typeof FILTERS)[number];

const DIR_TEXT: Record<Dir, string> = { up: "偏多", down: "偏空", flat: "中性" };

function dirClass(dir: Dir): string {
  if (dir === "up") return "text-up";
  if (dir === "down") return "text-down";
  return "text-muted";
}

function clock(ts: number): string {
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).format(new Date(ts));
}

function ago(ts: number, now: number): string {
  const minutes = Math.max(0, Math.round((now - ts) / 60_000));
  if (minutes < 1) return "刚刚";
  if (minutes < 60) return `${minutes} 分钟前`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} 小时前`;
  return `${Math.floor(hours / 24)} 天前`;
}

function keep(event: TradeEvent, filter: Filter): boolean {
  if (filter === "全部") return true;
  return event.markets.some((item) => item.market === filter);
}

function matchText(text: string, query: string): boolean {
  return text.toLowerCase().includes(query.trim().toLowerCase());
}

export function EventDesk({ initial }: { initial: EventBoard }) {
  const client = useQueryClient();
  const [filter, setFilter] = useState<Filter>("全部");
  const [query, setQuery] = useState("");
  const [busy, setBusy] = useState(false);
  const [sideOpen, setSideOpen] = useState(false);
  const [openId, setOpenId] = useState<string | null>(null);
  const data = useQuery({
    queryKey: ["events"],
    queryFn: () => getEvents({ data: { force: false } }),
    initialData: initial,
    initialDataUpdatedAt: Date.now(),
    staleTime: 15_000,
    refetchInterval: 20_000,
  });
  const board = data.data ?? initial;
  const events = useMemo(() => {
    return board.events.filter((event) => {
      if (!keep(event, filter)) return false;
      if (!query.trim()) return true;
      const blob = [event.title, event.whyOne, event.whyLevel, ...event.flashes.map((flash) => flash.title)].join(" ");
      return matchText(blob, query);
    });
  }, [board.events, filter, query]);
  const judge = events.filter((event) => event.stance === "判断");
  const hold = events.filter((event) => event.stance === "先放着");

  async function refresh() {
    setBusy(true);
    try {
      const next = await getEvents({ data: { force: true } });
      client.setQueryData(["events"], next);
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="mx-auto flex min-h-dvh w-full max-w-3xl flex-col gap-5 px-4 py-6">
      <header className="flex flex-col gap-3">
        <div className="flex items-start justify-between gap-3">
          <div className="flex flex-col gap-1">
            <p className="text-xs tracking-widest text-brass">交易工作台</p>
            <h1 className="text-2xl font-medium">流动性 · 事件</h1>
          </div>
          <button
            type="button"
            onClick={refresh}
            disabled={busy}
            className="inline-flex min-h-11 items-center gap-2 rounded-full border border-line bg-surface px-4 text-sm text-fg"
          >
            <RefreshCw className={busy ? "animate-spin" : ""} />
            现在对一次
          </button>
        </div>
        <p className="text-sm leading-relaxed text-muted">
          上方看四条线的资金松紧，下方把快讯收成可判断的事件。点卡片看维度或时间线。
        </p>
        <p className="text-xs text-faint">
          {clock(board.updatedAt)} 更新
          {board.sources.length ? ` · ${board.sources.join("、")}` : ""}
          {board.failedSources.length ? ` · ${board.failedSources.join("、")}没取到` : ""}
          {" · "}
          每 20 秒对一次源
        </p>
      </header>

      <LiquidityPanel />

      <section className="grid grid-cols-3 gap-2">
        <Stat label="扫到" value={String(board.scanned)} hint="条快讯" />
        <Stat label="收成" value={String(board.events.length)} hint="个事件" />
        <button type="button" onClick={() => setSideOpen(true)} className="rounded-lg border border-line bg-surface px-3 py-3 text-left">
          <p className="text-xs text-faint">未升格</p>
          <p className="text-2xl font-medium tabular-nums">{board.sidelined}</p>
          <p className="text-xs text-brass">点开看全部</p>
        </button>
      </section>

      <label className="flex min-h-11 items-center gap-2 rounded-lg border border-line bg-surface px-3">
        <Search className="text-faint" />
        <input
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="搜事件、快讯标题"
          className="min-h-11 w-full bg-transparent text-sm text-fg outline-none placeholder:text-faint"
        />
        {query ? (
          <button type="button" onClick={() => setQuery("")} className="text-sm text-muted">
            清空
          </button>
        ) : null}
      </label>

      <div className="flex flex-wrap gap-2">
        {FILTERS.map((item) => (
          <button
            key={item}
            type="button"
            aria-pressed={item === filter}
            onClick={() => setFilter(item)}
            className={
              item === filter
                ? "min-h-11 shrink-0 rounded-full bg-brass-soft px-4 text-sm text-brass"
                : "min-h-11 shrink-0 rounded-full border border-line bg-surface px-4 text-sm text-muted"
            }
          >
            {item}
          </button>
        ))}
      </div>

      <EventSection
        title="要判断"
        empty={query ? "没有对上这个搜索的事件。" : "这个范围里，现在没有需要判断的事件。"}
        events={judge}
        now={board.updatedAt}
        openId={openId}
        onToggle={(id) => setOpenId((current) => (current === id ? null : id))}
      />
      <EventSection
        title="收成了，先放着"
        empty={query ? "没有对上这个搜索的记账事件。" : "没有只需要记账的事件。"}
        events={hold}
        now={board.updatedAt}
        openId={openId}
        onToggle={(id) => setOpenId((current) => (current === id ? null : id))}
      />

      <button
        type="button"
        onClick={() => setSideOpen(true)}
        className="flex min-h-11 items-center justify-between rounded-lg border border-line bg-surface px-4 py-3 text-left text-sm"
      >
        <span>未升格 {board.sidelined} 条，点开看原文和链接</span>
        <ChevronDown className="text-faint" />
      </button>

      {sideOpen ? (
        <SideSheet board={board} query={query} onQuery={setQuery} onClose={() => setSideOpen(false)} />
      ) : null}
    </main>
  );
}

function Stat({ label, value, hint }: { label: string; value: string; hint: string }) {
  return (
    <div className="rounded-lg border border-line bg-surface px-3 py-3">
      <p className="text-xs text-faint">{label}</p>
      <p className="text-2xl font-medium tabular-nums">{value}</p>
      <p className="text-xs text-muted">{hint}</p>
    </div>
  );
}

function EventSection({
  title,
  empty,
  events,
  now,
  openId,
  onToggle,
}: {
  title: string;
  empty: string;
  events: TradeEvent[];
  now: number;
  openId: string | null;
  onToggle: (id: string) => void;
}) {
  return (
    <section className="flex flex-col gap-3">
      <h2 className="text-sm text-muted">
        {title}
        <span className="text-faint"> · {events.length}</span>
      </h2>
      {events.length === 0 && <p className="text-sm text-faint">{empty}</p>}
      {events.map((event) => (
        <EventCard key={event.id} event={event} now={now} open={openId === event.id} onToggle={() => onToggle(event.id)} />
      ))}
    </section>
  );
}

function EventCard({
  event,
  now,
  open,
  onToggle,
}: {
  event: TradeEvent;
  now: number;
  open: boolean;
  onToggle: () => void;
}) {
  const tone = event.level === "S" ? "border-l-up" : "border-l-brass";
  return (
    <article className={`flex flex-col rounded-lg border border-line border-l-4 bg-raise ${tone}`}>
      <button type="button" onClick={onToggle} className="flex flex-col gap-3 px-4 py-4 text-left">
        <div className="flex items-center justify-between gap-3 text-xs">
          <span className="flex items-center gap-2">
            <LevelMark level={event.level} stance={event.stance} />
            <span className="text-muted">{event.kind}</span>
          </span>
          <span className="text-faint">{ago(event.lastAt, now)}</span>
        </div>
        <h3 className="text-lg font-medium leading-snug">{event.title}</h3>
        <div className="flex flex-col gap-1">
          {event.markets.map((item) => (
            <p key={item.market} className="text-sm leading-relaxed">
              {item.market}
              <span className={dirClass(item.dir)}> {DIR_TEXT[item.dir]}</span>
              <span className="text-faint"> · {item.note}</span>
            </p>
          ))}
        </div>
        <p className="text-sm leading-relaxed text-muted">{event.whyOne}</p>
        <p className="text-sm leading-relaxed">{event.whyLevel}</p>
        <span className="inline-flex min-h-11 items-center gap-2 text-sm text-brass">
          <ChevronDown className={open ? "rotate-180" : ""} />
          {open ? "收起时间线" : `展开时间线 · ${event.flashes.length} 条`}
        </span>
      </button>
      {open ? (
        <ol className="flex flex-col gap-3 px-4 pb-4">
          {event.flashes.map((flash) => (
            <li key={flash.id} className="flex flex-col gap-1 border-t border-line pt-3">
              <p className="text-xs text-faint">
                {clock(flash.publishedAt)} · {flash.source}
              </p>
              {flash.url ? (
                <a href={flash.url} target="_blank" rel="noreferrer" className="inline-flex items-start gap-2 text-sm leading-relaxed text-brass underline">
                  {flash.title}
                  <ExternalLink className="mt-1 shrink-0" />
                </a>
              ) : (
                <p className="text-sm leading-relaxed">{flash.title}</p>
              )}
            </li>
          ))}
        </ol>
      ) : null}
    </article>
  );
}

function LevelMark({ level, stance }: { level: TradeEvent["level"]; stance: Stance }) {
  const cls = level === "S" ? "bg-up-soft text-up" : "bg-brass-soft text-brass";
  const text = level === "S" ? "重大" : stance === "判断" ? "要看" : "记账";
  return <span className={`rounded-full px-2 py-0.5 ${cls}`}>{text}</span>;
}

function SideSheet({
  board,
  query,
  onQuery,
  onClose,
}: {
  board: EventBoard;
  query: string;
  onQuery: (value: string) => void;
  onClose: () => void;
}) {
  const groups = board.side
    .map((group) => ({
      ...group,
      items: group.items.filter((item) => !query.trim() || matchText(`${item.title} ${item.source} ${group.reason}`, query)),
    }))
    .filter((group) => group.items.length > 0);

  return (
    <div className="fixed inset-0 z-20 flex items-end justify-center bg-bg/80 sm:items-center">
      <button type="button" aria-label="关闭未升格" onClick={onClose} className="absolute inset-0" />
      <section className="relative z-10 flex max-h-[88dvh] w-full max-w-3xl flex-col rounded-t-lg border border-line bg-raise sm:rounded-lg">
        <div className="flex items-center justify-between gap-3 border-b border-line px-4 py-3">
          <div>
            <p className="text-xs text-brass">未升格</p>
            <h2 className="text-lg font-medium">被挡下的 {board.sidelined} 条</h2>
          </div>
          <button type="button" onClick={onClose} className="inline-flex min-h-11 items-center gap-2 rounded-full border border-line px-4 text-sm">
            <X />
            关闭
          </button>
        </div>
        <label className="mx-4 mt-3 flex min-h-11 items-center gap-2 rounded-lg border border-line bg-surface px-3">
          <Search className="text-faint" />
          <input
            value={query}
            onChange={(event) => onQuery(event.target.value)}
            placeholder="在未升格里搜"
            className="min-h-11 w-full bg-transparent text-sm text-fg outline-none placeholder:text-faint"
          />
        </label>
        <div className="flex flex-col gap-4 overflow-y-auto px-4 py-4">
          {groups.length === 0 ? <p className="text-sm text-muted">没有对上的快讯。</p> : null}
          {groups.map((group) => (
            <div key={group.reason} className="flex flex-col gap-2">
              <p className="text-sm">
                {group.reason}
                <span className="text-muted"> · {group.items.length} 条</span>
              </p>
              {group.items.map((item) => (
                <SideRow key={item.id} item={item} />
              ))}
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}

function SideRow({ item }: { item: SideItem }) {
  const body = (
    <>
      <p className="text-xs text-faint">
        {clock(item.publishedAt)} · {item.source}
        {item.url ? "" : " · 这条源没有给链接"}
      </p>
      <p className="text-sm leading-relaxed">{item.title}</p>
    </>
  );
  if (!item.url) {
    return <div className="rounded-lg border border-line bg-surface px-3 py-3">{body}</div>;
  }
  return (
    <a href={item.url} target="_blank" rel="noreferrer" className="flex flex-col gap-1 rounded-lg border border-line bg-surface px-3 py-3 text-brass">
      {body}
      <span className="inline-flex items-center gap-1 text-xs">
        打开原文
        <ExternalLink />
      </span>
    </a>
  );
}
