import { useQuery } from "@tanstack/react-query";
import { ChevronDown, ChevronUp } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { getLiquidity } from "@/lib/liquidity/liquidity.functions";
import type { LineScore, LiquidityBoard } from "@/lib/liquidity/engine";

function toneColor(tone: string): string {
  if (tone === "extreme_loose" || tone === "loose") return "text-up";
  if (tone === "tight" || tone === "very_tight" || tone === "crisis") return "text-down";
  return "text-brass";
}

function ScoreCard({ line, open, onToggle }: { line: LineScore; open: boolean; onToggle: () => void }) {
  const color = toneColor(line.tone);
  return (
    <article className="min-w-0 flex-1 rounded-lg border border-line bg-surface">
      <button
        type="button"
        onClick={onToggle}
        className="flex w-full flex-col items-center gap-1 px-2 py-3 text-center"
      >
        <p className="truncate text-[11px] text-faint">{line.name}</p>
        <p className={`text-2xl font-medium tabular-nums leading-none ${color}`}>{line.score}</p>
        <p className={`text-xs ${color}`}>{line.label}</p>
        {open ? <ChevronUp className="mt-1 size-3.5 text-faint" /> : <ChevronDown className="mt-1 size-3.5 text-faint" />}
      </button>
      {open && (
        <div className="border-t border-line px-3 py-2.5 text-left text-xs">
          {line.composite && (
            <p className="mb-1.5 text-faint">
              GA {line.composite.globalScore}×{line.composite.globalWeight} + 产业 {line.composite.industryScore}×{line.composite.industryWeight}
            </p>
          )}
          <ul className="flex flex-col gap-1.5">
            {line.details.map((d) => (
              <li key={d.name}>
                <div className="flex justify-between gap-2">
                  <span className="truncate">{d.name}</span>
                  <span className="shrink-0 tabular-nums text-muted">{d.raw}</span>
                </div>
                <p className="truncate text-faint">{d.evidence}</p>
              </li>
            ))}
          </ul>
        </div>
      )}
    </article>
  );
}

function formatPrev(prev: LiquidityBoard | null): string {
  if (!prev) return "";
  const parts = prev.lines.map((l) => `${l.name.replace("全球基准 ", "").replace("半导体 ", "")} ${l.score}`);
  return `上次 ${parts.join(" / ")}`;
}

export function LiquidityPanel() {
  const [openId, setOpenId] = useState<string | null>(null);
  const prevRef = useRef<LiquidityBoard | null>(null);
  const [prevText, setPrevText] = useState("");

  const data = useQuery({
    queryKey: ["liquidity"],
    queryFn: () => getLiquidity(),
    staleTime: 60_000,
    refetchInterval: 120_000,
  });

  useEffect(() => {
    if (data.data && prevRef.current && data.data.updatedAt !== prevRef.current.updatedAt) {
      setPrevText(formatPrev(prevRef.current));
    }
    if (data.data) prevRef.current = data.data;
  }, [data.data]);

  if (data.isLoading && !data.data) {
    return (
      <section className="flex flex-col gap-2">
        <p className="text-xs text-faint">资金流动性计算中…</p>
      </section>
    );
  }

  const board = data.data;
  if (!board) return null;

  return (
    <section className="flex flex-col gap-2">
      <div className="flex items-baseline justify-between gap-3">
        <h2 className="text-sm text-muted">资金流动性</h2>
        <p className="truncate text-[11px] text-faint">
          {prevText || "100 = 极其宽松"}
        </p>
      </div>
      <div className="flex gap-2">
        {board.lines.map((line) => (
          <ScoreCard
            key={line.id}
            line={line}
            open={openId === line.id}
            onToggle={() => setOpenId((cur) => (cur === line.id ? null : line.id))}
          />
        ))}
      </div>
      {Object.keys(board.quotes).length > 0 && (
        <p className="text-[11px] text-faint">
          {board.quotes.dxy != null && `DXY ${board.quotes.dxy.toFixed(2)}`}
          {board.quotes.nasdaq_chg != null && ` · 纳指 ${board.quotes.nasdaq_chg >= 0 ? "+" : ""}${board.quotes.nasdaq_chg.toFixed(2)}%`}
          {board.quotes.sp500_chg != null && ` · 标普 ${board.quotes.sp500_chg >= 0 ? "+" : ""}${board.quotes.sp500_chg.toFixed(2)}%`}
        </p>
      )}
    </section>
  );
}