import { useState } from "react";
import type { Quake, Station, Wave } from "./types";
import { api, time } from "./api";
import { Activity, Download, MousePointer2 } from "lucide-react";
import { Empty } from "./ui";
export default function Waveforms({
  event,
  stations,
  onPick,
}: {
  event: Quake;
  stations: Station[];
  onPick?: (station: string, time: string) => void;
}) {
  const [waves, setWaves] = useState<Wave[]>([]),
    [busy, setBusy] = useState(false),
    [errors, setErrors] = useState<string[]>([]),
    [duration, setDuration] = useState(180),
    [gain, setGain] = useState(1),
    [component, setComponent] = useState("Z");
  const start = new Date(
    new Date(event.origin_time).getTime() - 20000,
  ).toISOString();
  const load = async () => {
    setBusy(true);
    setErrors([]);
    const data: Wave[] = [];
    const issues: string[] = [];
    const selected = stations.slice(0, 8);
    for (let i = 0; i < selected.length; i += 2) {
      await Promise.all(
        selected.slice(i, i + 2).map(async (s) => {
          try {
            data.push(
              await api<Wave>(
                `/waveforms/${encodeURIComponent(s.id)}?start=${start}&end=${new Date(new Date(start).getTime() + duration * 1000).toISOString()}`,
              ),
            );
          } catch (e) {
            issues.push(`${s.id}: ${(e as Error).message}`);
          }
        }),
      );
      setWaves([...data]);
      setErrors([...issues]);
    }
    setBusy(false);
  };
  const chartStations = stations.filter((s) =>
    waves.some((w) => w.station_id === s.id),
  );
  const maxDistance =
    Math.max(...chartStations.map((s) => s.distance_km || 0), 10) * 1.08;
  const y = (distance: number) => 52 + (distance / maxDistance) * 440;
  // Keep the physical distance axis while separating labels with leader lines.
  const labelY: Record<string, number> = {};
  let previousLabel = 520;
  [...chartStations]
    .sort((a, b) => (b.distance_km || 0) - (a.distance_km || 0))
    .forEach((s) => {
      labelY[s.id] = Math.min(y(s.distance_km || 0), previousLabel - 34);
      previousLabel = labelY[s.id];
    });
  const x = (seconds: number) => 120 + (seconds / duration) * 780;
  const paths = waves.map((w) => {
    const s = stations.find((s) => s.id === w.station_id)!;
    const trace =
      w.traces.find((t) => t.id.endsWith(component)) ||
      w.traces.find((t) =>
        t.id.endsWith(
          component === "E" ? "2" : component === "N" ? "1" : component,
        ),
      );
    if (!trace) return null;
    const scale = Math.max(
      ...trace.points.map((p) =>
        Math.max(Math.abs(p[1] || 0), Math.abs(p[2] || 0)),
      ),
      1,
    );
    const offset =
      (new Date(trace.start).getTime() - new Date(start).getTime()) / 1000;
    let d = "";
    trace.points.forEach((p) => {
      if (p[1] !== null && p[2] !== null) {
        d += `M${x(p[0] + offset).toFixed(2)},${(y(s.distance_km || 0) - (p[1] / scale) * 17 * gain).toFixed(2)}L${x(p[0] + offset).toFixed(2)},${(y(s.distance_km || 0) - (p[2] / scale) * 17 * gain).toFixed(2)}`;
      }
    });
    return { w, s, d, trace };
  });
  return (
    <section className="panel wave-panel">
      <div className="panel-head">
        <h3>
          <Activity size={17} /> 震中距–时间波形
        </h3>
        <span className="muted">真实 miniSEED · counts</span>
      </div>
      <div className="wave-toolbar">
        <label>
          分量{" "}
          <select
            value={component}
            onChange={(e) => setComponent(e.target.value)}
          >
            <option>Z</option>
            <option>N</option>
            <option>E</option>
          </select>
        </label>
        <label>
          窗口{" "}
          <select
            value={duration}
            onChange={(e) => setDuration(+e.target.value)}
          >
            <option value={180}>3 分钟</option>
            <option value={600}>10 分钟</option>
            <option value={1800}>30 分钟</option>
          </select>
        </label>
        <label>
          增益{" "}
          <input
            aria-label="波形增益"
            type="range"
            min=".3"
            max="3"
            step=".1"
            value={gain}
            onChange={(e) => setGain(+e.target.value)}
          />
        </label>
        <button
          className="primary"
          onClick={load}
          disabled={busy || !stations.length}
        >
          <Download size={14} />
          {busy ? "正在读取…" : "读取事件波形"}
        </button>
      </div>
      {waves.length ? (
        <div className="wave-canvas">
          <svg
            viewBox="0 0 940 550"
            onClick={(e) => {
              const rect = e.currentTarget.getBoundingClientRect();
              const px = ((e.clientX - rect.left) / rect.width) * 940,
                py = ((e.clientY - rect.top) / rect.height) * 550;
              if (px < 120 || px > 900) return;
              const station = chartStations.reduce((a, b) =>
                Math.abs(y(a.distance_km || 0) - py) <
                Math.abs(y(b.distance_km || 0) - py)
                  ? a
                  : b,
              );
              if (station)
                onPick?.(
                  station.id,
                  new Date(
                    new Date(start).getTime() +
                      ((px - 120) / 780) * duration * 1000,
                  ).toISOString(),
                );
            }}
          >
            <text x="10" y="22" className="axis-label">
              震中距 / km
            </text>
            {Array.from({ length: 7 }, (_, i) => {
              const seconds = (i * duration) / 6;
              return (
                <g key={i}>
                  <line
                    x1={x(seconds)}
                    x2={x(seconds)}
                    y1="36"
                    y2="505"
                    className="chart-grid"
                  />
                  <text
                    x={x(seconds)}
                    y="526"
                    className="axis-label"
                    textAnchor="middle"
                  >
                    {Math.round(seconds - 20)} s
                  </text>
                </g>
              );
            })}
            {paths.map(
              (p) =>
                p && (
                  <g key={p.w.station_id}>
                    <line
                      x1="120"
                      x2="900"
                      y1={y(p.s.distance_km || 0)}
                      y2={y(p.s.distance_km || 0)}
                      className="chart-grid"
                    />
                    <text
                      x="108"
                      y={labelY[p.s.id] - 5}
                      textAnchor="end"
                      className="trace-label"
                    >
                      {p.s.network}.{p.s.station}
                    </text>
                    <text
                      x="108"
                      y={labelY[p.s.id] + 10}
                      textAnchor="end"
                      className="axis-label"
                    >
                      {p.s.distance_km?.toFixed(1)}
                    </text>
                    <line
                      x1="111"
                      x2="119"
                      y1={labelY[p.s.id]}
                      y2={y(p.s.distance_km || 0)}
                      stroke="#60788a"
                      strokeWidth=".6"
                    />
                    <path d={p.d} className="wave-path" />
                  </g>
                ),
            )}
            {event.picks?.map((p) => {
              const s = chartStations.find((s) => s.id === p.station_id);
              const seconds =
                (new Date(p.time).getTime() - new Date(start).getTime()) / 1000;
              return (
                s &&
                seconds >= 0 &&
                seconds <= duration && (
                  <g key={p.id}>
                    <line
                      x1={x(seconds)}
                      x2={x(seconds)}
                      y1={y(s.distance_km || 0) - 22}
                      y2={y(s.distance_km || 0) + 22}
                      className={p.phase.startsWith("P") ? "pick-p" : "pick-s"}
                    />
                    <text
                      x={x(seconds) + 4}
                      y={y(s.distance_km || 0) - 22}
                      className="pick-label"
                    >
                      {p.phase}
                    </text>
                  </g>
                )
              );
            })}
          </svg>
        </div>
      ) : (
        <Empty>
          <Activity size={38} />
          <strong>加载事件附近台站的真实波形</strong>
          <span>
            按实际震中距排列{onPick ? " · 点击波形添加或修正震相" : ""}
          </span>
          <small>公共台站可能没有该时段数据；缺失波形会保留错误提示。</small>
        </Empty>
      )}
      <div className="wave-footer">
        <span>
          <MousePointer2 size={13} /> {onPick ? "点击拾取 · " : ""}
          纵轴为真实震中距
        </span>
        <span>T₀ {time(event.origin_time)} UTC</span>
        <span className="teal">P 波</span>
        <span className="amber">S 波</span>
      </div>
      {!!errors.length && (
        <details className="errors">
          <summary>{errors.length} 个台站数据不可用</summary>
          {errors.map((e) => (
            <p key={e}>{e}</p>
          ))}
        </details>
      )}
    </section>
  );
}
