import { useEffect, useRef, useState } from "react";
import { api, post, value, time } from "./api";
import type { Quake } from "./types";

export const eventTypes: Record<string, string> = {
  unknown: "未分类",
  earthquake: "地震",
  blast: "爆破",
  noise: "噪声",
  landslide: "滑坡相关事件",
  other: "其他",
};

export default function SciencePanel({
  event,
  admin,
  onChanged,
}: {
  event: Quake;
  admin: boolean;
  onChanged: () => void;
}) {
  const [busy, setBusy] = useState(false),
    [jobId, setJobId] = useState(""),
    [message, setMessage] = useState(""),
    [label, setLabel] = useState("earthquake"),
    [reason, setReason] = useState("");
  const science = event.science,
    quality = science?.quality,
    refinement = science?.refinement;
  const onChangedRef = useRef(onChanged);
  useEffect(() => {
    onChangedRef.current = onChanged;
  }, [onChanged]);
  useEffect(() => {
    if (!jobId) return;
    let active = true;
    const timer = window.setInterval(async () => {
      try {
        const job = await api<{ status: string; error: string | null }>(
          `/jobs/${jobId}`,
        );
        if (active && (job.status === "completed" || job.status === "failed")) {
          setJobId("");
          setMessage(
            job.status === "completed"
              ? "科学任务完成，结果已更新"
              : job.error || "任务失败，请查看任务记录",
          );
          onChangedRef.current();
        }
      } catch (e) {
        if (active) setMessage((e as Error).message);
      }
    }, 2000);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [jobId]);
  async function submit(kind: string) {
    setBusy(true);
    setMessage("");
    try {
      const result = await post<{ id: string }>(
        `/events/${encodeURIComponent(event.id)}/science/${kind}`,
        { version: event.version },
      );
      setJobId(result.id);
      setMessage(`任务已提交 ${result.id.slice(0, 8)}，完成后自动更新结果`);
    } catch (e) {
      setMessage((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <section className="science-panel">
      <h3>科学质量与精修</h3>
      <p className="muted">
        {quality
          ? {
              pass: "通过自动门槛",
              needs_review: "需要复核",
              insufficient: "台站证据不足",
            }[quality.status] || quality.status
          : "尚未评估"}
        {quality?.stale ? " · 结果已过期，请重新评估" : ""}
      </p>
      {quality?.checks.map((check) => (
        <p
          key={check.name}
          className={check.status === "pass" ? "teal" : "amber"}
        >
          {(
            {
              station_coverage: "有效台站",
              phase_count: "震相数",
              residual_rms_s: "残差 RMS",
              azimuth_gap_deg: "方位角空缺",
              location_flags: "定位质量标记",
              duplicate_picks: "重复震相",
            } as Record<string, string>
          )[check.name] || check.name}
          ：
          {Array.isArray(check.value)
            ? check.value.join("；") || "无"
            : (check.value ?? "待确定")}{" "}
          ·{" "}
          {check.status === "pass"
            ? "通过"
            : check.status === "unknown"
              ? "信息不足"
              : "需复核"}
        </p>
      ))}
      <p>
        事件类型：
        {
          eventTypes[
            science?.label && !science.label.stale
              ? science.label.label
              : quality?.classification.label || "unknown"
          ]
        }
        {quality?.classification.source === "manual" ? " · 人工确认" : ""}
      </p>
      {quality?.classification.probability != null && (
        <p className="muted">
          模型建议{" "}
          {eventTypes[quality.classification.suggested_label || "unknown"]} ·
          概率 {value(quality.classification.probability, 2)}
        </p>
      )}
      {refinement && (
        <>
          <p>
            精修建议 {refinement.count} 个 · {refinement.method} ·{" "}
            {refinement.applied ? "已应用，需重新定位" : "原始到时保留"}
            {refinement.stale ? " · 已过期" : ""}
          </p>
          <div className="table-scroll">
            <table>
              <thead>
                <tr>
                  <th>建议到时</th>
                  <th>调整秒数</th>
                  <th>信噪比</th>
                </tr>
              </thead>
              <tbody>
                {refinement.proposals
                  ?.filter((p) => p.accepted)
                  .map((p) => (
                    <tr key={p.pick_id}>
                      <td>{time(p.time)}</td>
                      <td>{value(p.shift_s, 2)}</td>
                      <td>{value(p.snr, 1)}</td>
                    </tr>
                  ))}
              </tbody>
            </table>
          </div>
        </>
      )}
      {admin && (
        <>
          <div className="science-toolbar">
            <button disabled={busy} onClick={() => submit("quality")}>
              重新评估质量
            </button>
            <button
              disabled={busy || event.status !== "candidate"}
              onClick={() => submit("refine")}
            >
              精修候选震相
            </button>
          </div>
          <label>
            人工事件类型
            <select
              aria-label="人工事件类型"
              value={label}
              onChange={(e) => setLabel(e.target.value)}
            >
              {Object.entries(eventTypes).map(([key, text]) => (
                <option key={key} value={key}>
                  {text}
                </option>
              ))}
            </select>
          </label>
          <label>
            分类依据
            <input
              value={reason}
              maxLength={500}
              onChange={(e) => setReason(e.target.value)}
              placeholder="结合波形、作业记录或现场证据"
            />
          </label>
          <button
            disabled={busy || reason.trim().length < 2}
            onClick={async () => {
              setBusy(true);
              try {
                await api(
                  `/events/${encodeURIComponent(event.id)}/science/label`,
                  {
                    method: "PUT",
                    body: JSON.stringify({
                      version: event.version,
                      label,
                      reason,
                    }),
                  },
                );
                setMessage("分类已保存");
                onChanged();
              } catch (e) {
                setMessage((e as Error).message);
              } finally {
                setBusy(false);
              }
            }}
          >
            保存人工分类
          </button>
        </>
      )}
      {message && <p role="status">{message}</p>}
      <p className="muted">
        质量门槛和模型分类用于辅助复核，保留事件来源和人工判断。
      </p>
    </section>
  );
}
