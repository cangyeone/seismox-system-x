import { useCallback, useEffect, useState } from "react";
import { api, post } from "./api";
import type { Job } from "./types";

interface Model {
  id: string;
  target: string;
  status: string;
  manifest: { metrics: Record<string, number | boolean> };
}
interface Dataset {
  id: string;
  summary: {
    manual_picks: number;
    events: number;
    classification_events: number;
  };
}
interface ScienceStatus {
  models: Model[];
  hot_waveforms: {
    enabled: boolean;
    channels: number;
    bytes: number;
    limit_mb: number;
  };
}

export default function TrainingPanel() {
  const [status, setStatus] = useState<ScienceStatus | null>(null),
    [datasets, setDatasets] = useState<Dataset[]>([]),
    [dataset, setDataset] = useState(""),
    [target, setTarget] = useState("refinement"),
    [job, setJob] = useState<Job | null>(null),
    [error, setError] = useState(""),
    [busy, setBusy] = useState(false);
  const load = useCallback(async () => {
    try {
      const [a, b] = await Promise.all([
        api<ScienceStatus>("/science"),
        api<{ items: Dataset[] }>("/science/datasets"),
      ]);
      setStatus(a);
      setDatasets(b.items);
    } catch (e) {
      setError((e as Error).message);
    }
  }, []);
  useEffect(() => {
    load();
  }, [load]);
  const watching =
    job && (job.status === "queued" || job.status === "running") ? job.id : "";
  useEffect(() => {
    if (!watching) return;
    let active = true;
    const timer = window.setInterval(async () => {
      try {
        const next = await api<Job>(`/jobs/${watching}`);
        if (active) {
          setJob(next);
          if (next.status === "completed" || next.status === "failed") load();
        }
      } catch (e) {
        if (active) setError((e as Error).message);
      }
    }, 2000);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [watching, load]);
  async function submit(path: string, payload: unknown) {
    setBusy(true);
    setError("");
    try {
      const result = await post<{ id: string }>(path, payload);
      setJob(await api<Job>(`/jobs/${result.id}`));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <section className="panel admin-section science-training-panel">
      <div className="panel-head">
        <h3>科学质量与训练回流</h3>
        <button type="button" onClick={load}>
          更新数据
        </button>
      </div>
      <p className="muted">
        只导出已复核事件中的人工震相和完整波形。按事件划分训练与独立验证集，候选模型通过门槛后才能批准，再到参数设置中选择启用。
      </p>
      {status && (
        <p>
          共享波形缓存：{status.hot_waveforms.enabled ? "开启" : "关闭"} ·{" "}
          {status.hot_waveforms.channels || 0} 通道 ·{" "}
          {((status.hot_waveforms.bytes || 0) / 1048576).toFixed(1)} /{" "}
          {status.hot_waveforms.limit_mb || 0} MiB
        </p>
      )}
      <div className="science-toolbar">
        <button
          type="button"
          disabled={busy || Boolean(watching)}
          onClick={() => submit("/science/datasets", { max_events: 100 })}
        >
          导出复核训练集
        </button>
        <label>
          训练数据集
          <select value={dataset} onChange={(e) => setDataset(e.target.value)}>
            <option value="">选择数据集</option>
            {datasets.map((d) => (
              <option key={d.id} value={d.id}>
                {d.id} · {d.summary.events} 事件 / {d.summary.manual_picks}{" "}
                人工震相 / {d.summary.classification_events} 分类事件
              </option>
            ))}
          </select>
        </label>
        <label>
          训练目标
          <select value={target} onChange={(e) => setTarget(e.target.value)}>
            <option value="refinement">震相到时精修模型</option>
            <option value="classification">事件类型分类模型</option>
          </select>
        </label>
        <button
          type="button"
          disabled={busy || Boolean(watching) || !dataset}
          onClick={() =>
            submit("/science/train", {
              dataset_id: dataset,
              target,
              epochs: 10,
            })
          }
        >
          提交离线训练
        </button>
      </div>
      {job && (
        <p role="status">
          任务 {job.id.slice(0, 8)} · {job.status} · {job.progress}
          {job.error ? ` · ${job.error}` : ""}
        </p>
      )}
      {error && (
        <p className="error-text" role="alert">
          {error}
        </p>
      )}
      <div className="table-scroll">
        <table>
          <thead>
            <tr>
              <th>模型 ID</th>
              <th>用途</th>
              <th>独立验证指标</th>
              <th>状态</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {status?.models.map((model) => (
              <tr key={model.id}>
                <td className="mono">{model.id}</td>
                <td>
                  {model.target === "refinement" ? "震相精修" : "事件分类"}
                </td>
                <td>
                  {Object.entries(model.manifest.metrics)
                    .filter(([key]) => key !== "approval_eligible")
                    .map(([key, val]) => (
                      <div key={key}>
                        {key}:{" "}
                        {typeof val === "number"
                          ? Number(val.toFixed(4))
                          : String(val)}
                      </div>
                    ))}
                </td>
                <td>{model.status === "approved" ? "已批准" : "候选"}</td>
                <td>
                  <button
                    type="button"
                    disabled={
                      busy ||
                      model.status === "approved" ||
                      !model.manifest.metrics.approval_eligible
                    }
                    onClick={async () => {
                      setBusy(true);
                      try {
                        await post(`/science/models/${model.id}/approve`, {});
                        await load();
                      } catch (e) {
                        setError((e as Error).message);
                      } finally {
                        setBusy(false);
                      }
                    }}
                  >
                    批准模型
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {!status?.models.length && (
        <p className="muted">
          尚无训练模型。分类默认保持未分类；精修可使用可配置的 AIC 基线。
        </p>
      )}
    </section>
  );
}
