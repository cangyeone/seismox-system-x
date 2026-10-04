import { useCallback, useEffect, useState } from "react";
import { api, time } from "./api";
import { RefreshCw, Activity } from "lucide-react";
interface Alert {
  state: string;
  activeAt: string;
  labels: Record<string, string>;
  annotations: Record<string, string>;
}
interface Status {
  prometheus_up: boolean;
  alertmanager_up: boolean;
  alerts: Alert[];
  time: string;
}
export default function Monitoring() {
  const [status, setStatus] = useState<Status | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const load = useCallback(async (signal?: AbortSignal) => {
    setBusy(true);
    try {
      const value = await api<Status>("/admin/monitoring", { signal });
      if (!signal?.aborted) {
        setStatus(value);
        setError("");
      }
    } catch (e) {
      if (!signal?.aborted) setError((e as Error).message);
    } finally {
      if (!signal?.aborted) setBusy(false);
    }
  }, []);
  useEffect(() => {
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      await load(abort.signal);
      if (!abort.signal.aborted) timer = setTimeout(poll, 15000);
    };
    void poll();
    return () => {
      abort.abort();
      clearTimeout(timer);
    };
  }, [load]);
  return (
    <section
      className="panel"
      aria-label="运行告警"
      style={{ marginBottom: 20 }}
    >
      <div className="panel-head">
        <h3>
          <Activity size={16} /> 运行告警
        </h3>
        <button type="button" disabled={busy} onClick={() => void load()}>
          <RefreshCw size={14} />
          {busy ? "检查中…" : "刷新告警"}
        </button>
      </div>
      <div style={{ padding: "12px 18px" }}>
        <div
          style={{
            display: "flex",
            flexWrap: "wrap",
            gap: "8px 20px",
            marginBottom: 12,
          }}
        >
          <span>
            Prometheus ·{" "}
            {status ? (status.prometheus_up ? "已连接" : "不可用") : "检查中"}
          </span>
          <span>
            Alertmanager ·{" "}
            {status ? (status.alertmanager_up ? "已连接" : "不可用") : "检查中"}
          </span>
        </div>
        {error && (
          <p role="alert" className="error-text">
            {error} · 上次结果可能已过期
          </p>
        )}
        {status && !status.prometheus_up && (
          <p role="alert">
            监测服务暂不可用，请检查服务状态；当前不能确认没有告警。
          </p>
        )}
        {status?.prometheus_up && !status.alerts.length && (
          <p role="status">当前没有待触发或已触发的告警。</p>
        )}
        <div style={{ maxHeight: 360, overflow: "auto" }}>
          {status?.alerts.map((alert) => (
            <article
              key={JSON.stringify(alert.labels)}
              style={{
                borderTop: "1px solid var(--border)",
                padding: "12px 0",
                overflowWrap: "anywhere",
              }}
            >
              <strong
                style={{
                  color:
                    alert.labels.severity === "critical"
                      ? "#fb7185"
                      : "#fbbf24",
                }}
              >
                {alert.state === "firing" ? "已触发" : "待触发"} ·{" "}
                {alert.annotations.summary || alert.labels.alertname}
              </strong>
              <p>
                {alert.labels.service ||
                  alert.labels.station ||
                  alert.labels.consumer ||
                  alert.labels.store ||
                  "系统"}{" "}
                · {time(alert.activeAt)} UTC
              </p>
            </article>
          ))}
        </div>
        <small>
          每 15 秒更新 · 仅后台展示告警，不发送外部通知
          {status ? ` · 更新于 ${time(status.time)} UTC` : ""}
        </small>
      </div>
    </section>
  );
}
