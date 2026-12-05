import { useEffect, useState } from "react";
import { BrainCircuit, ExternalLink } from "lucide-react";
import { api } from "./api";
import type { Quake } from "./types";

interface EventBrief {
  status: string;
  analysis?: string;
  context?: { sources: { kind: string; title: string; url: string }[] };
}

export default function HomeEventBrief({ event }: { event: Quake }) {
  const [brief, setBrief] = useState<EventBrief | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let prepare = true;
    const refresh = async () => {
      try {
        const next = await api<EventBrief>(`/broadcast/events/${encodeURIComponent(event.id)}/brief`, {
          method: prepare ? "POST" : "GET",
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]),
        });
        if (controller.signal.aborted) return;
        setBrief(next);
        if (next.status === "ready") return;
        prepare = ["deferred", "idle", "unavailable"].includes(next.status);
      } catch {
        if (controller.signal.aborted) return;
      }
      timer = setTimeout(refresh, 8000);
    };
    void refresh();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [event.id, event.version]);

  const sources = brief?.context?.sources.filter(({kind}) => ["event", "geology", "literature"].includes(kind)) ?? [];
  return (
    <section className="panel home-event-brief" aria-label="AI 事件解读">
      <div className="panel-head"><h3><BrainCircuit size={16} /> AI 事件解读</h3><span className="muted">{event.place}</span></div>
      <p>{brief?.analysis || "正在检索事件资料与区域文献…"}</p>
      {!!sources.length && <div className="home-brief-sources">
        {sources.slice(0, 6).map((source) => <a key={source.url} href={source.url} target="_blank" rel="noreferrer"><ExternalLink size={12} /> {source.kind === "literature" ? "文献" : "网页"} · {source.title}</a>)}
      </div>}
    </section>
  );
}
