import type { Stats } from "./types";

type Point = { label: string; count: number };
export const activityCharts = ["timeline", "magnitude", "sources", "regions", "depth", "quality"] as const;
export type ActivityChart = typeof activityCharts[number];
export function isActivityChart(value: string): value is ActivityChart {
  return activityCharts.some((kind) => kind === value);
}

function timeline(daily: Stats["daily"]): Point[] {
  if (daily.length <= 32) {
    return daily.map(({ date, count }) => ({ label: date, count }));
  }
  const counts = new Map<string, number>();
  for (const { date, count } of daily) {
    const month = date.slice(0, 7);
    const quarter = Math.ceil(Number(date.slice(5, 7)) / 3);
    const label = daily.length > 730 ? `${date.slice(0, 4)} Q${quarter}` : month;
    counts.set(label, (counts.get(label) ?? 0) + count);
  }
  return [...counts].map(([label, count]) => ({ label, count }));
}

export default function ActivityReportChart({
  kind,
  stats,
}: {
  kind: ActivityChart;
  stats: Stats;
}) {
  const isTimeline = kind === "timeline";
  const isMagnitude = kind === "magnitude";
  const points = kind === "regions" ? (stats.regions ?? []).map(({area, count}) => ({label: area, count}))
    : kind === "depth" ? Object.entries(stats.depth_histogram ?? {}).map(([label, count]) => ({ label, count }))
    : kind === "quality" ? [
        { label: "已复核", count: stats.reviewed },
        { label: "待复核", count: stats.candidates },
        { label: "震级缺失", count: stats.missing_magnitude },
      ]
    : isTimeline
    ? timeline(stats.daily)
    : isMagnitude
      ? stats.magnitude_histogram.map(({ magnitude, count }) => ({
          label: `${magnitude.toFixed(1)}–${(magnitude + 0.5).toFixed(1)}`,
          count,
        }))
      : Object.entries(stats.sources)
          .sort((a, b) => b[1] - a[1])
          .map(([label, count]) => ({
            label: label === "CENC" ? "中国地震台网" : label === "manual" ? "人工目录" : label,
            count,
          }));
  const title = { timeline: "收录事件时间分布", magnitude: "震级分布", sources: "目录来源", regions: "目录收录量较多的区域", depth: "已收录震源深度（km）", quality: "复核状态与数据缺项" }[kind];
  const interval =
    stats.daily.length > 730 ? "季度" : stats.daily.length > 32 ? "月份" : "UTC 日期";
  const note = isTimeline
    ? `按${interval}汇总，首尾分组可能为部分时段。0 表示当期未收录记录。`
    : isMagnitude
      ? `分箱步长 0.5，左闭右开。缺失震级 ${stats.missing_magnitude} 条，不计入分箱。`
      : { sources: "各来源的监测范围和完整性可能不同。", regions: "按目录地名聚合，显示记录数靠前的区域。", depth: "按报告目录中的已有深度分组，不能作为未来事件的深度或危险度估计。", quality: "缺失震级可能与复核状态重叠。" }[kind as "sources" | "regions" | "depth" | "quality"];
  const max = Math.max(1, ...points.map(({ count }) => count));
  return (
    <figure className={`activity-figure activity-figure-${kind}`}>
      <figcaption>
        <strong>{title}</strong>
        <span>{note}</span>
      </figcaption>
      {points.some(({ count }) => count > 0) ? (
        <>
          <div className="activity-figure-plot" aria-hidden="true">
            {points.map(({ label, count }, index) => (
              <div
                className="activity-figure-point"
                key={label}
                title={`${label} · ${count} 条`}
              >
                <div className="activity-figure-track">
                  <span style={{ "--bar-fill": `${(count / max) * 100}%` } as React.CSSProperties} />
                </div>
                <b>{count || "0"}</b>
                <small>
                  {kind !== "timeline" || index % Math.ceil(points.length / 8) === 0
                    ? isTimeline
                      ? label.slice(label.length === 10 ? 5 : 2)
                      : label
                    : ""}
                </small>
              </div>
            ))}
          </div>
          <details>
            <summary>查看图表数据</summary>
            <table>
              <thead><tr><th scope="col">分组</th><th scope="col">记录数</th></tr></thead>
              <tbody>
                {points.map(({ label, count }) => (
                  <tr key={label}><th scope="row">{label}</th><td>{count}</td></tr>
                ))}
              </tbody>
            </table>
          </details>
        </>
      ) : (
        <p>所选范围没有可绘制的记录。</p>
      )}
    </figure>
  );
}
