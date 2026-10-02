import { useAdmin } from "./auth";
import { useEffect, useState } from "react";
import { Sparkles, BarChart3, ArrowRight } from "lucide-react";
import { post, value } from "./api";
import type { Analysis as AnalysisResult } from "./types";
export default function AnalysisPage() {
  const admin = useAdmin();
  const [result, setResult] = useState<AnalysisResult | null>(null),
    [days, setDays] = useState(7),
    [source, setSource] = useState("all"),
    [question, setQuestion] = useState(
      "分析当前目录的质量、震级分布与地震活动性变化。",
    ),
    [llm, setLlm] = useState(false),
    [provider, setProvider] = useState("local"),
    [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const run = async (useModel: boolean) => {
    setBusy(true);
    setError("");
    try {
      setResult(
        await post<AnalysisResult>("/analysis", {
          days,
          source,
          question,
          use_llm: useModel,
          provider,
        }),
      );
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  useEffect(() => {
    run(false);
  }, [days, source]);
  const stats = result?.statistics;
  return (
    <>
      <div className="page-heading">
        <div>
          <h1>地震活动性分析</h1>
          <p>以目录统计为依据，结合小模型进行辅助解读</p>
        </div>
        <select value={days} onChange={(e) => setDays(+e.target.value)}>
          <option value={1}>过去 24 小时</option>
          <option value={7}>过去 7 天</option>
          <option value={30}>过去 30 天</option>
          <option value={3650}>过去 10 年</option>
        </select>
        <select value={source} onChange={(e) => setSource(e.target.value)}>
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
      <div className="analysis-charts">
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
      </div>
      <section className="panel analysis-assistant">
        <div className="panel-head">
          <h3>
            <Sparkles size={18} /> 目录分析助手
          </h3>
          <span className="muted">
            仅传输统计摘要 · 总预算 &lt; 8000 tokens
          </span>
        </div>
        <div className="assistant-body">
          <div>
            {admin ? (
              <>
                <textarea
                  aria-label="分析问题"
                  value={question}
                  onChange={(e) => setQuestion(e.target.value)}
                  maxLength={1000}
                />
                <div className="assistant-options">
                  <select
                    aria-label="分析模型来源"
                    value={provider}
                    onChange={(e) => setProvider(e.target.value)}
                  >
                    <option value="local">本地小模型 / 开发板 2B</option>
                    <option value="cloud">在线大模型</option>
                  </select>
                  <label>
                    <input
                      type="checkbox"
                      checked={llm}
                      onChange={(e) => setLlm(e.target.checked)}
                    />
                    启用模型分析
                  </label>
                  <button
                    className="primary"
                    disabled={busy}
                    onClick={() => run(llm)}
                  >
                    {busy ? "分析中…" : "开始分析"}
                    <ArrowRight size={15} />
                  </button>
                </div>
              </>
            ) : (
              <p className="note">
                此处公开展示目录统计；地图中的 AI
                解读、地质资料和科普可直接观看。自定义模型分析请登录后台。
              </p>
            )}
            {error && <p className="error-text">{error}</p>}
          </div>
          <div className="analysis-text">
            <span className="teal">
              {result?.mode === "llm" ? result.model : "统计分析"}
            </span>
            <p>{result?.text || "选择数据范围并开始分析。"}</p>
            {result?.total_budget && (
              <small>输入上限 + 输出预算：{result.total_budget} tokens</small>
            )}
          </div>
        </div>
        <div className="analysis-caveats">
          {result?.mode === "llm" && (
            <p>
              模型文字仅供辅助解读；数量、单位和结论应与上方统计核对，2B
              模型仍可能出现推理错误。
            </p>
          )}
          {stats?.caveats.map((c) => (
            <p key={c}>{c}</p>
          ))}
        </div>
      </section>
    </>
  );
}
