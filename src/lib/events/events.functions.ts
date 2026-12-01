import { createServerFn } from "@tanstack/react-start";

export const getEvents = createServerFn({ method: "GET" })
  .validator((input: unknown) => {
    if (!input || typeof input !== "object") return { force: false };
    return { force: Boolean((input as { force?: unknown }).force) };
  })
  .handler(async ({ data }) => {
    const { buildEvents } = await import("./source.server");
    return buildEvents(data.force);
  });
