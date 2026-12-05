import { useAdmin } from "./auth";
import { lazy, Suspense, useEffect, useRef, useState } from "react";
const MarkdownReport = lazy(() => import("./MarkdownReport"));
import { Sparkles, BarChart3, ExternalLink } from "lucide-react";
import { api, temporaryFailure, value } from "./api";
import type { Analysis as AnalysisResult, AnalysisReference } from "./types";
const defaultQuestion = "分析当前目录的质量、震级分布与地震活动性变化。";
interface ReportStatus {
  status: string;
  message?: string;
  report?: AnalysisResult;
  generated_at?: string;
}
function wait(ms: number, signal: AbortSignal) {
  return new Promise<void>((resolve) => {
    if (signal.aborted) return resolve();
    const stop = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", stop);
      resolve();
    };
    const timer = setTimeout(stop, ms);
    signal.addEventListener("abort", stop, { once: true });
  });
}
function ReferenceLinks({ title, items }: { title: string; items?: AnalysisReference[] }) {
  return <section className="analysis-source-group">
    <h4>{title}</h4>
    {items?.length ? <ul>{items.map((item) => <li key={item.url}>
      <a href={item.url} target="_blank" rel="noreferrer">
        <span className="analysis-source-number">{item.label}</span>
        <span>{item.title}</span><ExternalLink size={12} />
      </a>
      {item.authors && <small>{item.authors}</small>}
    </li>)}</ul> : <p className="muted">暂无引用</p>}
  </section>;
}
export default function AnalysisPage() {
  const admin = useAdmin();
  const [result, setResult] = useState<AnalysisResult | null>(null),
    [days, setDays] = useState(7),
    [source, setSource] = useState("all"),
    [question, setQuestion] = useState(defaultQuestion),
    [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const request = useRef<AbortController | null>(null);
  const [progress, setProgress] = useState("");
  useEffect(() => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setResult(null);
    setError("");
    setBusy(false);
    setProgress("");
    const refresh = async () => {
      while (!controller.signal.aborted) {
        try {
          const stats = await api<AnalysisResult>("/analysis", {
            method: "POST",
            body: JSON.stringify({ days, source, use_llm: false }),
            signal: AbortSignal.any([controller.signal, AbortSignal.timeout(9000)]),
          });
          if (!controller.signal.aborted) { setResult(stats); setProgress(""); }
          return;
        } catch (error) {
          if (controller.signal.aborted) return;
          if (!temporaryFailure(error)) { setError((error as Error).message); return; }
          setProgress("目录统计更新延迟，正在重试…");
          await wait(8000, controller.signal);
        }
      }
    };
    void refresh();
    return () => {
      controller.abort();
      request.current?.abort();
    };
  }, [days, source]);
  const run = async () => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError("");
    setProgress("正在提交智能解读报告任务…");
    try {
      if (admin && question !== defaultQuestion) {
        setProgress(
          "模型正在生成报告…",
        );
        const result = await api<AnalysisResult>("/analysis", {
          method: "POST",
          body: JSON.stringify({
            days,
            source,
            question,
            use_llm: true,
            provider: "activity",
          }),
          signal: controller.signal,
        });
        if (!controller.signal.aborted) setResult(result);
      } else {
        const path = `/analysis/report?days=${days}&source=${encodeURIComponent(source)}`;
        const started = Date.now();
        let prepare: boolean = true;
        while (!controller.signal.aborted) {
          let result: ReportStatus;
          try {
            result = await api<ReportStatus>(path, {
              method: prepare ? "POST" : "GET",
              signal: AbortSignal.any([controller.signal, AbortSignal.timeout(9000)]),
            });
          } catch (error) {
            if (!temporaryFailure(error) || Date.now() - started > 240000) throw error;
            setProgress("报告服务连接延迟，正在重试…");
            await wait(4000, controller.signal);
            continue;
          }
          if (controller.signal.aborted) return;
          if (result.status === "ready" && result.report) {
            setResult(result.report);
            break;
          }
          if (result.status === "failed") throw new Error(result.message);
          if (Date.now() - started > 240000)
            throw new Error("模型任务仍在处理中，稍后再次点击可读取结果。");
          setProgress(result.message || "等待智能解读报告…");
          prepare = result.status === "idle" || result.status === "deferred";
          await wait(1500, controller.signal);
        }
      }
    } catch (e) {
      if (!controller.signal.aborted) setError((e as Error).message);
    } finally {
      if (!controller.signal.aborted) {
        setBusy(false);
        setProgress("");
      }
    }
  };
  const stats = result?.statistics;
  const hasActivityReport = result?.mode === "llm" && result.provider === "activity";
  return (
    <>
      <div className="page-heading analysis-page-header">
        <div>
          <div className="analysis-title-actions">
            <h1>智能解读</h1>
            <button className="primary analysis-run" disabled={busy} onClick={() => void run()}>
              <Sparkles size={15} />{busy ? "分析中…" : "生成智能解读报告"}
            </button>
          </div>
          <p>结合目录统计和 DeepSeek 生成智能解读报告</p>
        </div>
        <select
          aria-label="分析时间范围"
          value={days}
          onChange={(e) => setDays(+e.target.value)}
        >
          <option value={1}>过去 24 小时</option>
          <option value={7}>过去 7 天</option>
          <option value={30}>过去 30 天</option>
          <option value={3650}>过去 10 年</option>
        </select>
        <select
          aria-label="分析目录来源"
          value={source}
          onChange={(e) => setSource(e.target.value)}
        >
          <option value="all">全部来源</option>
          <option value="USGS">USGS</option>
          <option value="CENC">中国地震台网</option>
          <option value="SeismicX">本系统检测</option>
          <option value="manual">人工目录</option>
        </select>
      </div>
      <div className="metrics">
        <div>
          <span>目录事件</span>
          <b>
            {stats?.count ?? "—"}
            <small>个</small>
          </b>
        </div>
        <div>
          <span>最大震级</span>
          <b>
            {value(stats?.magnitude_max)}
            <small>M</small>
          </b>
        </div>
        <div>
          <span>已复核 / 候选</span>
          <b>
            {stats?.reviewed ?? 0}
            <small>/ {stats?.candidates ?? 0}</small>
          </b>
        </div>
        <div>
          <span>缺失震级</span>
          <b>
            {stats?.missing_magnitude ?? 0}
            <small>个</small>
          </b>
        </div>
      </div>
      {!hasActivityReport && <div className="analysis-charts">
        <section className="panel">
          <div className="panel-head">
            <h3>
              <BarChart3 size={17} /> 每日事件数
            </h3>
            <span>UTC</span>
          </div>
          <div className="bar-chart">
            {stats?.daily.slice(-30).map((d, i, all) => (
              <div key={d.date} title={`${d.date}: ${d.count}`}>
                <b>{d.count || ""}</b>
                <span
                  style={{
                    height: `${Math.max(2, (d.count / Math.max(1, ...all.map((x) => x.count))) * 160)}px`,
                  }}
                />
                <small>
                  {i % Math.max(1, Math.floor(all.length / 7)) === 0
                    ? d.date.slice(5)
                    : ""}
                </small>
              </div>
            ))}
          </div>
        </section>
        <section className="panel">
          <div className="panel-head">
            <h3>震级分布</h3>
            <span>分箱 ΔM = 0.5</span>
          </div>
          <div className="bar-chart amber-bars">
            {stats?.magnitude_histogram.map((d, _, all) => (
              <div key={d.magnitude}>
                <b>{d.count}</b>
                <span
                  style={{
                    height: `${Math.max(2, (d.count / Math.max(1, ...all.map((x) => x.count))) * 160)}px`,
                  }}
                />
                <small>{d.magnitude.toFixed(1)}</small>
              </div>
            ))}
          </div>
        </section>
      </div>}
      <section className="panel analysis-assistant">
        <div className="panel-head">
          <h3>
            <Sparkles size={18} /> 目录分析助手
          </h3>
          <span className="muted">DeepSeek V4 Flash</span>
        </div>
        <div className="assistant-body activity-report-layout">
          <aside className="analysis-references" aria-label="报告参考来源">
            <ReferenceLinks title="参考文献" items={result?.references?.literature} />
            <ReferenceLinks title="网页来源" items={result?.references?.web} />
            {admin && (
              <details className="analysis-custom-question">
                <summary>自定义分析问题</summary>
                <textarea
                  aria-label="分析问题"
                  value={question}
                  onChange={(e) => setQuestion(e.target.value)}
                  maxLength={1000}
                  disabled={busy}
                />
              </details>
            )}
          </aside>
          <div
            className={`analysis-text${hasActivityReport ? " activity-report-content" : ""}`}
            aria-label="目录分析报告"
            aria-busy={busy}
          >
            <span className="teal">
              {result?.mode === "llm" ? result.model : "统计分析"}
            </span>
            {error && <p role="alert" className="error-text">{error}</p>}
            {progress && (
              <p role="status" className="analysis-progress">
                {progress}
              </p>
            )}
            <Suspense fallback={<p>正在准备报告…</p>}>
              <MarkdownReport
                text={result?.text || "选择数据范围并开始分析。"}
                statistics={hasActivityReport ? stats : undefined}
              />
            </Suspense>
            {result?.total_budget && (
              <small>输入上限 + 输出预算：{result.total_budget} tokens</small>
            )}
            {result?.truncated && (
              <p role="status" className="analysis-progress">
                报告达到输出上限，内容可能未完整。
              </p>
            )}
          </div>
        </div>
        <div className="analysis-caveats">
          {result?.mode === "llm" && (
            <p>模型文字供辅助解读，数量和单位以目录统计为准。</p>
          )}
          {stats?.caveats.map((c) => (
            <p key={c}>{c}</p>
          ))}
        </div>
      </section>
    </>
  );
}
