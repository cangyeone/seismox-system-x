import { useEffect, useState } from "react";
import { api, time } from "./api";
import { Badge } from "./ui";
import type { Job } from "./types";
import { Cpu, Database, Workflow, KeyRound } from "lucide-react";
interface Config {
  algorithms: {
    installed: boolean;
    revision: string;
    picker: string;
    association: string;
    location: string;
    domain: string;
  };
  llm: {
    model: string;
    base_url: string;
    context_tokens: number;
    output_tokens: number;
  };
  seedlink: string;
  queue_capacity: number;
  retention_days: number;
  disk_limit_gb: number;
}
export function Jobs({ jobs }: { jobs: Job[] }) {
  return (
    <section className="panel">
      <div className="panel-head">
        <h3>
          <Workflow size={17} /> 编目任务
        </h3>
        <span className="muted">持久化队列 · 最近 50 项</span>
      </div>
      <div className="table-scroll">
        <table>
          <thead>
            <tr>
              <th>创建时间 UTC</th>
              <th>任务</th>
              <th>状态</th>
              <th>进度 / 结果</th>
            </tr>
          </thead>
          <tbody>
            {jobs.map((j) => (
              <tr key={j.id}>
                <td className="mono">{time(j.created_at)}</td>
                <td>
                  {(
                    {
                      detect: "自动编目",
                      relocate: "重新定位",
                      sync: "数据同步",
                    } as Record<string, string>
                  )[j.kind] || j.kind}
                  <small className="block mono">{j.id.slice(0, 10)}</small>
                </td>
                <td>
                  <Badge status={j.status} />
                </td>
                <td className="job-result">
                  {j.error ? (
                    <details>
                      <summary className="error-text">查看失败原因</summary>
                      <pre>{j.error}</pre>
                    </details>
                  ) : j.result ? (
                    <details>
                      <summary>
                        {JSON.parse(j.result).message || "查看运行结果"}
                      </summary>
                      <pre>{JSON.stringify(JSON.parse(j.result), null, 2)}</pre>
                    </details>
                  ) : (
                    j.progress || "等待工作进程"
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {!jobs.length && (
          <p className="inline-empty">
            还没有任务。可从台站页或事件复核页创建自动编目任务。
          </p>
        )}
      </div>
    </section>
  );
}
export default function SettingsPage({ jobs }: { jobs: Job[] }) {
  const [config, setConfig] = useState<Config | null>(null),
    [error, setError] = useState(""),
    [token, setToken] = useState("");
  useEffect(() => {
    api<Config>("/settings")
      .then(setConfig)
      .catch((e) => setError(e.message));
  }, []);
  return (
    <>
      <div className="page-heading">
        <div>
          <h1>数据与模型</h1>
          <p>连接状态、算法版本与任务运行记录</p>
        </div>
      </div>
      {error && <p className="error-text">{error}</p>}
      <div className="settings-grid">
        <section className="panel">
          <div className="panel-head">
            <h3>
              <Database size={17} /> 数据接入
            </h3>
          </div>
          <dl>
            <dt>全球台站</dt>
            <dd>EarthScope FDSN · IU / II</dd>
            <dt>实时参考目录</dt>
            <dd>USGS · M2.5+ · 24 h</dd>
            <dt>区域波形</dt>
            <dd>SCEDC / EarthScope / GEOFON / EIDA</dd>
            <dt>SeedLink</dt>
            <dd className="mono">{config?.seedlink}</dd>
            <dt>波形缓存</dt>
            <dd>
              {config?.retention_days} 天 / {config?.disk_limit_gb} GB 上限
            </dd>
            <dt>任务队列</dt>
            <dd>SQLite WAL · 上限 {config?.queue_capacity}</dd>
          </dl>
        </section>
        <section className="panel">
          <div className="panel-head">
            <h3>
              <Cpu size={17} /> 编目算法
            </h3>
            <Badge
              status={config?.algorithms.installed ? "online" : "waiting"}
            />
          </div>
          <dl>
            <dt>震相检测</dt>
            <dd>{config?.algorithms.picker}</dd>
            <dt>多台关联</dt>
            <dd>{config?.algorithms.association}</dd>
            <dt>定位</dt>
            <dd>{config?.algorithms.location}</dd>
            <dt>适用范围</dt>
            <dd>{config?.algorithms.domain}</dd>
            <dt>技能版本</dt>
            <dd className="mono">{config?.algorithms.revision.slice(0, 12)}</dd>
          </dl>
        </section>
      </div>
      <section className="panel model-settings">
        <div className="panel-head">
          <h3>小模型服务</h3>
          <span>OpenAI 兼容接口 / Ollama</span>
        </div>
        <dl>
          <dt>模型</dt>
          <dd>{config?.llm.model}</dd>
          <dt>接口</dt>
          <dd>{config?.llm.base_url}</dd>
          <dt>上下文预算</dt>
          <dd>
            总计 ≤{config?.llm.context_tokens} tokens；输出 ≤
            {config?.llm.output_tokens}
          </dd>
        </dl>
        <p className="note">
          服务端通过 .env 配置 SEISMICX_LLM_BASE_URL、SEISMICX_LLM_MODEL 和
          SEISMICX_LLM_API_KEY。密钥不会发送到网页。
        </p>
      </section>
      <section className="panel token-panel">
        <h3>
          <KeyRound size={17} /> 工作台访问令牌
        </h3>
        <input
          type="password"
          aria-label="API访问令牌"
          value={token}
          onChange={(e) => setToken(e.target.value)}
          placeholder="仅在服务器启用访问控制时填写"
        />
        <button
          onClick={() => {
            sessionStorage.setItem("seismicx-token", token);
            window.location.reload();
          }}
        >
          连接
        </button>
      </section>
      <Jobs jobs={jobs} />
    </>
  );
}
