import { useEffect, useState } from "react";
import { ExternalLink, LibraryBig } from "lucide-react";
import { api } from "../api";
import type { Quake } from "../types";

interface LiteratureResult {
  status: string;
  area?: string;
  message: string;
  papers: {
    id: string;
    title: string;
    journal: string;
    year: string;
    page?: number;
    intro: string;
    excerpt: string;
    summary_url: string;
  }[];
}

export default function LiteratureCard({ event }: { event: Quake }) {
  const [result, setResult] = useState<LiteratureResult | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setResult(null);
    api<LiteratureResult>(`/broadcast/events/${encodeURIComponent(event.id)}/literature`, {
      signal: controller.signal,
    }).then(setResult).catch(() => {
      if (!controller.signal.aborted) {
        setResult({ status: "unavailable", message: "文献检索暂不可用", papers: [] });
      }
    });
    return () => controller.abort();
  }, [event.id, event.version, attempt]);

  return (
    <>
      <div className="broadcast-card-title">
        <LibraryBig size={16} />
        <h3>知识库检索</h3>
        {result?.area && <span className="literature-area" title={result.area}>{result.area}</span>}
      </div>
      {(!result || result.status !== "ready") && (
        <div className="literature-message" role="status">
          {result?.message || "正在检索该地震区域的文献…"}
          {(result?.status === "deferred" || result?.status === "unavailable") && (
            <button type="button" onClick={() => setAttempt(attempt + 1)}>重试</button>
          )}
        </div>
      )}
      {result?.papers.map((paper) => (
        <article className="literature-paper" key={paper.summary_url}>
          <h4><a href={paper.summary_url} target="_blank" rel="noreferrer">{paper.title} <ExternalLink size={11} /></a></h4>
          <small>{[paper.journal, paper.year, paper.page ? `第 ${paper.page} 页` : ""].filter(Boolean).join(" · ")}</small>
          <p><strong>一句简介 </strong>{paper.intro}</p>
          <blockquote>{paper.excerpt}</blockquote>
        </article>
      ))}
    </>
  );
}
