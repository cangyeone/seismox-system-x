import { useEffect, useState } from "react";
import { Cpu, Activity, Radio, Layers } from "lucide-react";
import { api, time, value } from "./api";
interface EdgeState {
  cluster?: {
    multi_node: boolean;
    lease_seconds: number;
    checkpoint_stations: number;
    association_retrying_groups: number;
    domains: {
      kind: string;
      partitions: number;
      owned_partitions: number;
      unassigned_partitions: number;
    }[];
    nodes: {
      kind: string;
      node: string;
      live: boolean;
      owned_partitions: number;
      report: {
        assigned_stations?: number;
        active_stations?: number;
        over_capacity?: number;
        backlog_windows?: number;
        error_stations?: number;
      };
    }[];
  };
  platform_name: string;
  enabled: boolean;
  backend: string;
  max_stations: number;
  interval_seconds: number;
  window_seconds: number;
  disk_free_gb: number;
  picking?: {
    window_samples: number;
    step_samples: number;
    overlap_samples: number;
    sampling_mode: string;
    sample_rate_hz: number;
    use_diff: boolean;
    batch_size: number;
  };
  association?: {
    jobs: number;
    error?: string;
    errors?: { station: string; error: string }[];
  };
  edge?: {
    active_stations?: number;
    interval_seconds?: number;
    processed_stations: number;
    windows?: number;
    backlog_windows?: number;
    pending_picks?: number;
    warmup_stations?: number;
    waiting_stations?: number;
    sample_rates_hz?: number[];
    buffer_bytes?: number;
    discarded_on_gap?: number;
    input_lag_median_seconds?: number;
    input_lag_p95_seconds?: number;
    stale_stations?: number;
    max_input_lag_seconds?: number;
    online_seen: number;
    subscribed: number;
    picks: number;
    cycle_seconds: number;
    lagging: boolean;
    heartbeat: string;
    window_start: string;
    window_end: string;
    error?: string;
    errors?: { station: string; error: string }[];
    association_jobs: number;
  };
  npu?: {
    batch_size: number;
    batches: number;
    inference_seconds: number;
    backend: string;
    stations: number;
    heartbeat: string;
  };
  llm?: { busy: boolean; model: string };
  benchmark?: { median_seconds: number; max_abs_error: number };
  recent_picks: {
    id: string;
    station_id: string;
    phase: string;
    time: string;
    score: number;
    run?: string;
  }[];
}
export default function EdgePage() {
  const [state, setState] = useState<EdgeState | null>(null),
    [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    const load = () =>
      api<EdgeState>("/edge/status")
        .then((x) => {
          if (active) {
            setState(x);
            setError("");
          }
        })
        .catch((e) => active && setError(e.message));
    load();
    const timer = setInterval(load, 8000);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, []);
  const edge = state?.edge,
    npu = state?.npu;
  return (
    <>
      <div className="page-heading">
        <div>
          <h1>边缘推理</h1>
          <p>
            {npu?.backend || state?.backend || "推理服务"} · 连续三分量处理 ·
            区域关联与定位
          </p>
        </div>
        <span className="badge reviewed">{state?.backend || "加载中"}</span>
      </div>
      {error && <div className="alert error-text">{error}</div>}
      {!state?.enabled && (
        <div className="alert">此部署尚未启用连续处理；手动编目仍可使用。</div>
      )}
      <div className="metrics">
        <div>
          <span>
            <Radio size={15} /> 本节点已预热台站
          </span>
          <b>
            {edge?.active_stations ?? edge?.processed_stations ?? "—"}
            <small>/ {edge?.subscribed ?? 0} 订阅</small>
          </b>
        </div>
        <div>
          <span>
            <Cpu size={15} /> 模型计算时间
          </span>
          <b>
            {value(npu?.inference_seconds, 3)}
            <small>s</small>
          </b>
        </div>
        <div>
          <span>
            <Layers size={15} /> 批量 / 批次
          </span>
          <b>
            {npu?.batch_size ?? 8}
            <small>/ {npu?.batches ?? 0}</small>
          </b>
        </div>
        <div>
          <span>
            <Activity size={15} /> 全流程耗时
          </span>
          <b>
            {value(edge?.cycle_seconds, 1)}
            <small>
              / {edge?.interval_seconds ?? state?.interval_seconds ?? 60} s
            </small>
          </b>
        </div>
      </div>
      <section className="panel">
        <div className="panel-head">
          <h3>计算节点与分片</h3>
          <span>
            {state?.cluster?.multi_node
              ? "多机协作"
              : "单机运行 · 已具备集群接口"}
          </span>
        </div>
        <p className="admin-description">
          台站按稳定分片分配；失效节点的租约到期后由存活节点接管。当前租约{" "}
          {state?.cluster?.lease_seconds ?? 60} 秒，共享进度覆盖{" "}
          {state?.cluster?.checkpoint_stations ?? 0}{" "}
          台。关联时间片重叠执行，计算任务由共享队列分发到 worker。
        </p>
        {state?.cluster?.domains.map((d) => (
          <p className="admin-description" key={d.kind}>
            {d.kind === "picking" ? "拾取" : "关联调度"}：{d.owned_partitions} /{" "}
            {d.partitions} 个分片已接管
            {d.unassigned_partitions > 0
              ? ` · ${d.unassigned_partitions} 个等待接管`
              : ""}
          </p>
        ))}
        {!!state?.cluster?.association_retrying_groups && (
          <p className="alert error-text">
            {state.cluster.association_retrying_groups}{" "}
            个关联区域正在重试，进度不会越过失败时间片。
          </p>
        )}
        <div className="table-scroll">
          <table>
            <thead>
              <tr>
                <th>节点</th>
                <th>职责</th>
                <th>状态</th>
                <th>分片</th>
                <th>分配 / 已预热台站</th>
                <th>积压窗口</th>
                <th>容量 / 错误</th>
              </tr>
            </thead>
            <tbody>
              {state?.cluster?.nodes.map((n) => (
                <tr key={`${n.kind}:${n.node}`}>
                  <td className="mono">{n.node}</td>
                  <td>{n.kind === "picking" ? "拾取" : "关联调度"}</td>
                  <td>
                    {n.live
                      ? n.kind === "association" && !n.owned_partitions
                        ? "待命"
                        : "在线"
                      : "离线"}
                  </td>
                  <td>{n.owned_partitions}</td>
                  <td>
                    {n.report.assigned_stations ?? "—"} /{" "}
                    {n.report.active_stations ?? "—"}
                  </td>
                  <td>{n.report.backlog_windows ?? "—"}</td>
                  <td>
                    {n.live
                      ? `${n.report.over_capacity ? `超出 ${n.report.over_capacity} 台` : "正常"} · ${n.report.error_stations ?? 0} 项错误`
                      : "—"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {!state?.cluster?.nodes.length && (
          <p className="inline-empty">
            等待拾取节点注册；新增机器须连接相同的 PostgreSQL 和共享对象存储。
          </p>
        )}
      </section>
      <div className="settings-grid">
        <section className="panel">
          <div className="panel-head">
            <h3>本节点连续处理状态</h3>
          </div>
          <dl>
            <dt>最新周期 UTC</dt>
            <dd>{time(edge?.heartbeat)}</dd>
            <dt>输入窗长 / 新增步长</dt>
            <dd>
              {state?.picking?.window_samples ?? 10240} /{" "}
              {state?.picking?.step_samples ?? 1024} 点 · 重叠{" "}
              {state?.picking?.overlap_samples ?? 9216} 点
            </dd>
            <dt>采样模式 / 实际频率</dt>
            <dd>
              {state?.picking?.sampling_mode === "native"
                ? "原始采样，不重采样"
                : `重采样至 ${state?.picking?.sample_rate_hz ?? 100} Hz`}{" "}
              · {edge?.sample_rates_hz?.join(" / ") || "等待采样"} Hz
            </dd>
            <dt>本轮窗口 / 待固定震相</dt>
            <dd>
              {edge?.windows ?? 0} / {edge?.pending_picks ?? 0}
            </dd>
            <dt>预热台站 / 采样缓存</dt>
            <dd>
              {edge?.warmup_stations ?? 0} 台 /{" "}
              {value((edge?.buffer_bytes ?? 0) / 1024 ** 2, 1)} MiB
            </dd>
            <dt>等待三分量到齐</dt>
            <dd>{edge?.waiting_stations ?? 0} 台 · 保留缓存与重叠候选</dd>
            <dt>关联时间窗</dt>
            <dd>{state?.window_seconds} 秒 · 仅使用已固定震相</dd>
            <dt>本轮固定震相 / 最近关联任务</dt>
            <dd>
              {edge?.picks ?? 0} /{" "}
              {state?.association?.jobs ?? edge?.association_jobs ?? 0}
            </dd>
            <dt>采样延迟 中位 / P95</dt>
            <dd>
              {value(edge?.input_lag_median_seconds, 1)} /{" "}
              {value(edge?.input_lag_p95_seconds, 1)} 秒
            </dd>
            <dt>超时或无采样</dt>
            <dd>
              {edge?.stale_stations ?? 0} 台 · 阈值{" "}
              {edge?.max_input_lag_seconds ?? 180} 秒
            </dd>
            <dt>计算进度</dt>
            <dd>
              {edge?.lagging
                ? `${edge.backlog_windows ?? 0} 个窗口待追赶；检查三分量完整性与处理耗时`
                : edge
                  ? "本周期计算已完成"
                  : "等待连续数据"}
            </dd>
            <dt>本地模型 {state?.llm?.model || ""}</dt>
            <dd>
              {state?.llm?.busy
                ? "分析中 · 与震相推理协调计算资源"
                : "可用 · 按需调用"}
            </dd>
            <dt>剩余磁盘</dt>
            <dd>{state?.disk_free_gb} GB</dd>
          </dl>
          {edge?.error && <p className="error-text">{edge.error}</p>}
          {state?.association?.error && (
            <p className="error-text">关联：{state.association.error}</p>
          )}
          {state?.association?.errors?.map((e) => (
            <p className="error-text" key={e.station}>
              关联 {e.station}：{e.error}
            </p>
          ))}
        </section>
        <section className="panel">
          <div className="panel-head">
            <h3>算法与容量</h3>
          </div>
          <dl>
            <dt>震相模型</dt>
            <dd>
              PNSN v3 · {npu?.backend || state?.backend} · Pg / Sg / Pn / Sn
            </dd>
            <dt>每批输入</dt>
            <dd>
              {state?.picking?.batch_size ?? 16} × 3 ×{" "}
              {state?.picking?.window_samples ?? 10240} ·{" "}
              {state?.picking?.use_diff ? "原始 + 差分" : "原始分支"}
            </dd>
            <dt>当前配置容量</dt>
            <dd>{state?.max_stations} 台（受数据完整性影响）</dd>
            <dt>计算基准</dt>
            <dd>
              {state?.benchmark
                ? `${(state.benchmark.median_seconds * 1000).toFixed(2)} ms / 批`
                : "尚未载入实测记录"}
            </dd>
            <dt>精度对照</dt>
            <dd>
              {state?.benchmark
                ? `最大概率差 ${state.benchmark.max_abs_error.toFixed(6)}`
                : "以实测为准"}
            </dd>
          </dl>
          <p className="inline-empty">
            原始震相不是已定位地震。区域多台关联通过后才进入候选目录。计算基准不等于整机台站容量。
          </p>
        </section>
      </div>
      <section className="panel">
        <div className="panel-head">
          <h3>实时震相</h3>
          <span className="muted">
            已退出重叠区 · 概率择优后固定 · 最近50条
          </span>
        </div>
        <div className="table-scroll">
          <table>
            <thead>
              <tr>
                <th>台站</th>
                <th>震相</th>
                <th>到时 UTC</th>
                <th>置信度</th>
                <th>推理</th>
              </tr>
            </thead>
            <tbody>
              {state?.recent_picks.map((p) => (
                <tr key={p.id}>
                  <td className="mono">{p.station_id}</td>
                  <td className={p.phase.startsWith("P") ? "teal" : "amber"}>
                    {p.phase}
                  </td>
                  <td className="mono">{time(p.time)}</td>
                  <td>{p.score.toFixed(3)}</td>
                  <td>{p.run || npu?.backend || state?.backend}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {!state?.recent_picks.length && (
            <p className="inline-empty">等待完整三分量波形与模型检测结果。</p>
          )}
        </div>
      </section>
      {!!edge?.errors?.length && (
        <details className="panel errors">
          <summary>
            {edge.errors.length} 个台站在本周期尚未满足连续处理条件
          </summary>
          {edge.errors.map((x) => (
            <p key={x.station}>
              {x.station}：{x.error}
            </p>
          ))}
        </details>
      )}
    </>
  );
}
