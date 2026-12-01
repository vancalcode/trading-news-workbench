import { createFileRoute } from "@tanstack/react-router";
import { EventDesk } from "@/components/events/event-desk";
import { getEvents } from "@/lib/events/events.functions";

export const Route = createFileRoute("/")({
  loader: () => getEvents({ data: { force: false } }),
  pendingComponent: Pending,
  pendingMs: 400,
  component: Home,
});

function Home() {
  const initial = Route.useLoaderData();
  return <EventDesk initial={initial} />;
}

function Pending() {
  return (
    <main className="mx-auto flex min-h-dvh max-w-3xl flex-col gap-3 px-4 py-8">
      <p className="text-xs tracking-widest text-brass">事件台</p>
      <h1 className="text-2xl font-medium">先把快讯收成事件</h1>
      <p className="text-sm text-muted">正在对华尔街见闻和新浪快讯，第一次会稍慢。</p>
    </main>
  );
}
