import { createServerFn } from "@tanstack/react-start";
import { buildLiquidity, fetchQuotes, type LiquidityBoard } from "./engine";
import { buildEvents } from "../events/source.server";

export const getLiquidity = createServerFn({ method: "GET" }).handler(async (): Promise<LiquidityBoard> => {
  const [quotes, board] = await Promise.all([fetchQuotes(), buildEvents(false)]);
  const flashes = board.events.flatMap((e) => e.flashes).map((f) => ({ title: f.title, source: f.source }));
  return buildLiquidity(flashes, quotes);
});
