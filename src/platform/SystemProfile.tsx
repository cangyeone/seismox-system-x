import { Activity, Cpu, GitMerge, LocateFixed, Radio, Waves } from "lucide-react";
import { time, value } from "./api";
import type { Overview } from "./types";

export interface SystemData {
  time: string;
  algorithms: {
    picker: { name: string; window_samples: number; step_samples: number; batch_size: number; sampling_mode: string; sample_rate_hz: number };
    association: { name: string; window_seconds: number; min_phases: number };
    location: { name: string; coordinate_mode: string };
    magnitude: { name: string; automatic: boolean };
  };
  performance: {
    active: boolean;
    heartbeat?: string;
    processed_stations?: number;
    cycle_seconds?: number;
    windows?: number;
    backlog_windows?: number;
    picks?: number;
    input_lag_p95_seconds?: number;
  };
}

export default function SystemProfile({ configuration, data, overview }: {
  configuration: boolean;
  data: SystemData | null;
  overview: Overview | null;
}) {
  const metrics = data?.performance;
  const algorithms = data?.algorithms;
  return (
    <>
      <div className="page-heading">
        <div><h1>{configuration ? "配置展示" : "系统性能"}</h1><p>{configuration ? "观澜自动编目的算法与当前运行参数" : "台站在线情况与最近一轮震相拾取"}</p></div>
        {data && <span className="muted">更新于 {time(data.time)} UTC</span>}
      </div>
      {!configuration && <>
        <div className="metrics">
          <div><span><Radio size={16} /> 在线台站</span><b>{overview?.online ?? "—"}<small> / {overview?.enabled ?? "—"}</small></b></div>
          <div><span><Cpu size={16} /> 上轮处理台站</span><b>{metrics?.processed_stations ?? "—"}</b></div>
          <div><span><Activity size={16} /> 拾取周期</span><b>{value(metrics?.cycle_seconds, 2)}<small>秒</small></b></div>
          <div><span><Waves size={16} /> 拾取积压</span><b>{metrics?.backlog_windows ?? "—"}<small>窗</small></b></div>
        </div>
        <section className="panel system-profile-detail">
          <h2>连续检测 · {algorithms?.picker.name ?? "PNSN v3"}</h2>
          <dl>
            <dt>最近一轮</dt><dd>{metrics?.heartbeat ? `${time(metrics.heartbeat)} UTC` : "等待运行数据"}</dd>
            <dt>处理窗口 / 已固定震相</dt><dd>{metrics?.windows ?? "—"} / {metrics?.picks ?? "—"}</dd>
            <dt>台站采样延迟中位数</dt><dd>{value(overview?.latency_s)} 秒</dd>
            <dt>拾取输入延迟 P95</dt><dd>{value(metrics?.input_lag_p95_seconds)} 秒</dd>
          </dl>
        </section>
      </>}
      {configuration && <div className="system-algorithms">
        <section className="panel system-profile-detail"><Cpu size={20} /><h2>震相检测 · PNSN v3</h2><p>三分量滑窗批量识别震相，重叠区保留概率最高的候选。</p>
          <dl><dt>窗口 / 步长</dt><dd>{algorithms ? `${algorithms.picker.window_samples} / ${algorithms.picker.step_samples} 点` : "—"}</dd>
            <dt>批量窗口数</dt><dd>{algorithms?.picker.batch_size ?? "—"}</dd><dt>拾取采样方式</dt><dd>{algorithms ? algorithms.picker.sampling_mode === "native" ? "原始采样率" : `重采样至 ${algorithms.picker.sample_rate_hz} Hz` : "—"}</dd></dl>
        </section>
        <section className="panel system-profile-detail"><GitMerge size={20} /><h2>多台站关联 · Python REAL</h2><p>结合震相到时与区域走时约束，搜索满足多台站观测的事件候选。</p>
          <dl><dt>关联事件窗</dt><dd>{algorithms?.association.window_seconds ?? "—"} 秒</dd><dt>最少关联震相</dt><dd>{algorithms?.association.min_phases ?? "—"}</dd></dl>
        </section>
        <section className="panel system-profile-detail"><LocateFixed size={20} /><h2>震源定位 · {algorithms?.location.name ?? "—"}</h2><p>计算发震时间、位置和深度。Bayes Location 支持经纬度与投影公里坐标的独立走时模型。</p>
          <dl><dt>当前坐标</dt><dd>{algorithms ? algorithms.location.coordinate_mode === "projected" ? "投影公里坐标" : "经纬度" : "—"}</dd></dl>
        </section>
        <section className="panel system-profile-detail"><Waves size={20} /><h2>震级计算 · SeismicX ML / DD1</h2><p>使用台站仪器响应、震中距和区域修正曲线计算地方震级。</p>
          <dl><dt>定位后自动计算</dt><dd>{algorithms ? algorithms.magnitude.automatic ? "已启用" : "已关闭" : "—"}</dd></dl>
        </section>
      </div>}
    </>
  );
}
