import { useQuery } from "@tanstack/react-query";
import { ChevronDown, ChevronUp } from "lucide-react";
import { useState } from "react";
import { getLiquidity } from "@/lib/liquidity/liquidity.functions";
import type { LineScore } from "@/lib/liquidity/engine";

function toneClass(tone: string): string {
  if (tone === "extreme_loose" || tone === "loose") return "text-up border-up";
  if (tone === "tight" || tone === "very_tight" || tone === "crisis") return "text-down border-down";
  return "text-brass border-brass";
}

function ScoreCard({ line, open, onToggle }: { line: LineScore; open: boolean; onToggle: () => void }) {
  const cls = toneClass(line.tone);
  return (
    <article className={`rounded-lg border bg-surface ${cls.includes("border-") ? "border-l-4 " + cls.split(" ")[1] : "border-line"}`}>
      <button type="button" onClick={onToggle} className="flex w-full items-center justify-between gap-3 px-4 py-3 text-left">
        <div className="flex flex-col gap-0.5">
          <p className="text-xs text-faint">{line.name}</p>
          <p className={`text-3xl font-medium tabular-nums ${cls.split(" ")[0]}`}>{line.score}</p>
          <p className="text-sm">{line.label}</p>
        </div>
        <div className="flex items-center gap-2 text-sm text-muted">
          <span className="hidden sm:inline max-w-[140px] truncate">{line.meaning}</span>
          {open ? <ChevronUp className="size-4" /> : <ChevronDown className="size-4" />}
        </div>
      </button>
      {open && (
        <div className="border-t border-line px-4 py-3 text-sm">
          {line.composite && (
            <p className="mb-2 text-xs text-faint">
              全球 {line.composite.globalScore}×{line.composite.globalWeight} + 产业 {line.composite.industryScore}×{line.composite.industryWeight}
            </p>
          )}
          <ul className="flex flex-col gap-2">
            {line.details.map((d) => (
              <li key={d.name} className="flex flex-col gap-0.5">
                <div className="flex items-baseline justify-between">
                  <span>{d.name}</span>
                  <span className="tabular-nums text-muted">
                    {d.raw} × {d.weight}% = {d.weighted}
                  </span>
                </div>
                <span className="text-xs text-faint">{d.evidence}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </article>
  );
}

export function LiquidityPanel() {
  const [openId, setOpenId] = useState<string | null>(null);
  const data = useQuery({
    queryKey: ["liquidity"],
    queryFn: () => getLiquidity(),
    staleTime: 60_000,
    refetchInterval: 120_000,
  });

  if (data.isLoading) {
    return (
      <section className="flex flex-col gap-3">
        <h2 className="text-sm text-muted">资金流动性</h2>
        <p className="text-sm text-faint">正在计算…</p>
      </section>
    );
  }

  const board = data.data;
  if (!board) return null;

  return (
    <section className="flex flex-col gap-3">
      <div className="flex items-baseline justify-between">
        <h2 className="text-sm text-muted">资金流动性</h2>
        <p className="text-xs text-faint">100 = 极其宽松 · 每 2 分钟更新</p>
      </div>
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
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
        <p className="text-xs text-faint">
          行情锚：
          {board.quotes.dxy != null && ` DXY ${board.quotes.dxy.toFixed(2)}`}
          {board.quotes.nasdaq_chg != null && ` · 纳指期货 ${board.quotes.nasdaq_chg >= 0 ? "+" : ""}${board.quotes.nasdaq_chg.toFixed(2)}%`}
          {board.quotes.sp500_chg != null && ` · 标普期货 ${board.quotes.sp500_chg >= 0 ? "+" : ""}${board.quotes.sp500_chg.toFixed(2)}%`}
        </p>
      )}
    </section>
  );
}
