import { useEffect, useRef, useState } from "react";
import { api, post, value } from "./api";
import { Field } from "./ui";
import type { Job, Quake } from "./types";

type StationML = {
  station_id: string;
  ml?: number;
  max_amp_e_um?: string;
  max_amp_n_um?: string;
  period_e_s?: string;
  period_n_s?: string;
  reason?: string;
};
type Calculation = {
  status: string;
  message: string;
  region: string;
  magnitude: number | null;
  stations: number;
  spread: number | null;
  input_version: number;
  result_version: number;
  station_results?: StationML[];
  excluded?: StationML[];
};
export default function MagnitudePanel({
  event,
  onComplete,
}: {
  event: Quake;
  onComplete: () => void;
}) {
  const completed = useRef(onComplete);
  useEffect(() => {
    completed.current = onComplete;
  }, [onComplete]);
  const [region, setRegion] = useState(""),
    [task, setTask] = useState(""),
    [busy, setBusy] = useState(false),
    [message, setMessage] = useState(""),
    [error, setError] = useState("");
  useEffect(() => {
    if (!task) return;
    let disposed = false;
    const timer = setInterval(async () => {
      try {
        const job = await api<Job>(`/jobs/${encodeURIComponent(task)}`);
        if (disposed) return;
        setMessage(job.progress || "等待震级工作进程");
        if (job.status === "completed" || job.status === "failed") {
          setTask("");
          setBusy(false);
          if (job.error) setError(job.error);
          else
            setMessage(
              JSON.parse(job.result || "{}").message || "震级计算完成",
            );
          completed.current();
        }
      } catch (e) {
        if (!disposed) setError((e as Error).message);
      }
    }, 2000);
    return () => {
      disposed = true;
      clearInterval(timer);
    };
  }, [task]);
  let result: Calculation | undefined;
  try {
    const found = JSON.parse(event.provenance || "{}").magnitude;
    if (typeof found === "object" && found?.station_results) result = found;
  } catch {
    /* legacy provenance */
  }
  return (
    <section
      className="relocate magnitude-panel"
      aria-label="震级计算与逐台诊断"
    >
      <h4>响应标定震级 · ML</h4>
      <p>
        SeismicX skill · seedtools DD1。使用 S
        波窗、水平分量和事件时段的仪器响应；区域曲线须适用于该事件。
      </p>
      <form
        onSubmit={async (e) => {
          e.preventDefault();
          setBusy(true);
          setError("");
          try {
            const job = await post<{ id: string }>(
              `/events/${encodeURIComponent(event.id)}/magnitude`,
              region ? { region } : {},
            );
            setTask(job.id);
            setMessage("已提交独立震级任务，完成后自动刷新结果。");
          } catch (e) {
            setError((e as Error).message);
            setBusy(false);
          }
        }}
      >
        <Field label="本次 ML 区域曲线">
          <select
            aria-label="本次 ML 区域曲线"
            value={region}
            onChange={(e) => setRegion(e.target.value)}
          >
            <option value="">使用后台配置</option>
            {["R11", "R12", "R13", "R14", "R15"].map((r) => (
              <option key={r}>{r}</option>
            ))}
          </select>
        </Field>
        <button
          className="full"
          disabled={busy || !event.picks?.some((p) => p.phase.startsWith("S"))}
        >
          {busy ? "震级计算中…" : "计算候选 ML"}
        </button>
      </form>
      {message && <p role="status">{message}</p>}
      {error && (
        <p role="alert" className="error-text">
          {error}
        </p>
      )}
      {result && (
        <div>
          <h4>
            {result.status === "computed"
              ? `ML ${value(result.magnitude, 2)} · ${result.region}`
              : "本次未得到有效 ML"}
          </h4>
          <p>{result.message}</p>
          <p className="muted">
            有效台站 {result.stations} · 台站 ML 极差 {value(result.spread, 2)}{" "}
            · 输入事件 v{result.input_version}
          </p>
          {event.version > result.result_version && (
            <p className="amber">
              此后事件记录有变更，请核验震级是否需要重算。
            </p>
          )}
          <details>
            <summary>
              逐台振幅、周期与 ML（{result.station_results?.length || 0}）
            </summary>
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>台站</th>
                    <th>ML</th>
                    <th>水平振幅 E/N · μm</th>
                    <th>周期 E/N · s</th>
                  </tr>
                </thead>
                <tbody>
                  {result.station_results?.map((r) => (
                    <tr key={r.station_id}>
                      <td>{r.station_id}</td>
                      <td>{value(r.ml, 2)}</td>
                      <td>
                        {r.max_amp_e_um || "—"} / {r.max_amp_n_um || "—"}
                      </td>
                      <td>
                        {r.period_e_s || "—"} / {r.period_n_s || "—"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </details>
          {!!result.excluded?.length && (
            <details>
              <summary>未使用台站及原因（{result.excluded.length}）</summary>
              {result.excluded.map((r, i) => (
                <p key={r.station_id + i}>
                  <b>{r.station_id}</b> · {r.reason}
                </p>
              ))}
            </details>
          )}
        </div>
      )}
    </section>
  );
}
