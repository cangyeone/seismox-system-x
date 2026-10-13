import LocationSettings, {
  locationLabels,
  locationOptions,
  locationFieldVisible,
  type LocationRegistry,
} from "./LocationSettings";
import Users from "./Users";
import type { AdminSession } from "./auth";
import Monitoring from "./Monitoring";
import StorageStatus from "./StorageStatus";
import TrainingPanel from "./TrainingPanel";
import { useEffect, useState } from "react";
import { api, time, setCSRF } from "./api";
import { Badge } from "./ui";
import type { Job } from "./types";
import {
  Workflow,
  ShieldCheck,
  SlidersHorizontal,
  Save,
  RefreshCw,
} from "lucide-react";
type Values = Record<string, string | number | boolean>;
export interface RuntimeSettings {
  revision: number;
  config: Record<string, Values>;
  updated_at: string | null;
}
interface Config {
  location_models?: LocationRegistry;
  runtime: RuntimeSettings;
  runtime_schema: {
    $defs: Record<
      string,
      {
        properties: Record<
          string,
          {
            minimum?: number;
            maximum?: number;
            minLength?: number;
            maxLength?: number;
            type: string;
            enum?: string[];
          }
        >;
      }
    >;
  };
  algorithms: {
    picker: string;
    association: string;
    location: string;
    revision: string;
  };
  seedlink: string;
  cloud_llm: { configured: boolean };
}
const sections = [
  [
    "science",
    "震相精修与目录质量",
    "精修作为独立任务执行，默认仅生成建议。模型需先通过独立验证并批准；自动质量门槛不会代替人工确认。",
    "ScienceConfig",
  ],
  [
    "picking",
    "连续滑窗与批量拾取",
    "PNSN v3 · 默认每新增 1024 点触发一次，输入 10240 点三分量。原始与差分分支批量计算，重叠区按最高概率保留，退出重叠区并完成相邻峰抑制后才固定。",
    "Picking",
  ],
  [
    "storage",
    "循环存储与外部归档",
    "本地按期限或容量先到的限制清理最旧波形。外部归档不限期限，换盘挂载到相同路径后自动继续。正在写入、待处理的波形及独立保存的事件证据不会被循环清理。",
    "StoragePolicy",
  ],
  [
    "phase",
    "震相筛选",
    "PNSN v3 · 原始连续波形不滤波。阈值分别用于 P / S 震相进入关联前的筛选；原始拾取保留。",
    "Phase",
  ],
  [
    "association",
    "多台站关联",
    "Python REAL · 区域台网。搜索网格上限 50,000 点，防止过密网格占满计算资源。",
    "Association",
  ],
  [
    "location",
    "震源定位",
    "Bayes Location · 经纬度与投影公里坐标使用独立走时模型；定位结果包含不确定性与链间诊断。",
    "Location",
  ],
  [
    "magnitude",
    "震级计算 ML",
    "SeismicX skill · seedtools DD1。自动定位后由独立工作进程计算；启用前选择适用区域曲线与范围。预滤波仅用于震级响应处理，连续拾取保持原始波形。",
    "Magnitude",
  ],
  [
    "system",
    "系统与模型",
    "下一轮采集目录、推理或模型任务自动读取。已开始的编目任务保留提交时的参数版本。",
    "System",
  ],
];
const labels: Record<string, string> = {
  refinement_enabled: "自动提交震相精修",
  refinement_method: "精修方法",
  refinement_model_id: "已批准的精修模型 ID",
  refinement_apply: "应用自动精修建议（之后需重新定位）",
  refinement_max_shift_s: "最大到时调整 / 秒",
  refinement_min_snr: "精修最小信噪比",
  quality_min_stations: "目录最少有效台站",
  quality_min_picks: "目录最少震相数",
  quality_max_rms_s: "目录最大残差 RMS / 秒",
  quality_max_azimuth_gap: "目录最大方位角空缺 / 度",
  classification_model_id: "已批准的事件分类模型 ID",
  classification_min_probability: "事件分类最低模型概率",
  ...locationLabels,
  auto_enabled: "定位后自动计算 ML",
  region: "ML 区域修正曲线",
  scope_south: "自动 ML 适用范围 · 南界纬度 / °",
  scope_north: "自动 ML 适用范围 · 北界纬度 / °",
  scope_west: "自动 ML 适用范围 · 西界经度 / °",
  scope_east: "自动 ML 适用范围 · 东界经度 / °",
  min_stations: "ML 最少有效台站数",
  max_stations: "ML 单事件最多台站数",
  max_distance_km: "ML 最大震中距 / km",
  require_two_horizontals: "要求双水平分量",
  max_station_deviation: "台站 ML 偏离中位数最大值",
  freqmin: "震级带通低频 / Hz",
  freqmax: "震级带通高频 / Hz",
  pre_filt_f1: "响应预滤波 f1 / Hz",
  pre_filt_f2: "响应预滤波 f2 / Hz",
  pre_filt_f3: "响应预滤波 f3 / Hz",
  pre_filt_f4: "响应预滤波 f4 / Hz",
  response_water_level: "响应反卷积水位 / dB",
  local_retention_hours: "本地保留期限 / 小时（0 = 不限期限）",
  local_max_gb: "本地波形最大容量 / GiB（0 = 不限容量）",
  local_reserve_gb: "本地最小剩余空间 / GiB",
  local_warning_gb: "本地空间告警阈值 / GiB",
  external_enabled: "启用外部硬盘归档",
  external_mount: "外部硬盘挂载路径",
  external_max_gb: "外部归档最大容量 / GiB（0 = 使用磁盘可用容量）",
  external_reserve_gb: "外部磁盘最小剩余空间 / GiB",
  external_warning_gb: "外部空间告警阈值 / GiB",
  external_full_mode: "外部空间不足时",
  window_samples: "单窗输入长度 / 采样点（推荐 10240）",
  step_samples: "每次新增采样点 / 步长",
  min_gap_samples: "同类震相最小间距 / 采样点",
  batch_size: "每批台站窗口数",
  use_diff: "v3 一阶差分分支",
  sampling_mode: "拾取采样率模式",
  sample_rate_hz: "目标采样率 / Hz（重采样模式）",
  poll_seconds: "新采样检查间隔 / s",
  max_windows_per_station: "单轮每台最大追赶窗口数",
  p_threshold: "P 震相置信度",
  s_threshold: "S 震相置信度",
  search_radius_deg: "关联搜索半径 / °",
  max_depth_km: "关联最大深度 / km",
  grid_spacing_deg: "水平搜索步长 / °",
  depth_spacing_km: "深度搜索步长 / km",
  event_window_s: "事件分离时间 / s",
  max_azimuth_gap_deg: "最大方位角空缺 / °",
  min_p: "最少 P 震相",
  min_s: "最少 S 震相",
  min_total: "最少总震相",
  min_both: "最少 P+S 双震相台站",
  max_origin_std_s: "最大发震时刻标准差 / s",
  min_ps_separation_s: "最小 P–S 间隔 / s",
  window_multiplier: "到时窗口倍数",
  jobs: "REAL 并行线程",
  vp: "P 波速度 / km·s⁻¹",
  vs: "S 波速度 / km·s⁻¹",
  velocity_name: "速度模型名称",
  min_picks: "定位最少震相数",
  min_depth: "定位最小深度 / km",
  max_depth: "定位最大深度 / km",
  pad_degree: "定位边界扩展 / °",
  grid_lat: "纬度网格点数",
  grid_lon: "经度网格点数",
  grid_depth: "深度网格点数",
  origin_time_pad: "发震时间搜索扩展 / s",
  platform_name: "系统名称",
  catalog_poll_seconds: "全球 / 中国目录轮询 / s",
  broadcast_ai_interval_seconds: "自动 AI 解读最小间隔 / s",
  edge_interval_seconds: "多台站关联周期 / s",
  edge_window_seconds: "关联使用的已固定震相时间窗 / s",
  edge_max_input_lag_seconds: "允许输入数据延迟 / s",
  edge_max_stations: "每轮最大处理台站数",
  edge_input_delay_seconds: "波形缓冲等待 / s",
  broadcast_llm_provider: "演播 AI 来源（解读 / 科普）",
  llm_base_url: "本地模型接口 / v1",
  llm_model: "本地模型名称",
  llm_context_tokens: "模型总上下文预算 / tokens",
  llm_output_tokens: "模型最大输出 / tokens",
  cloud_llm_base_url: "在线模型接口 / v1",
  cloud_llm_model: "在线模型名称",
};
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
                      magnitude: "响应标定震级",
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
    [draft, setDraft] = useState<RuntimeSettings | null>(null),
    [error, setError] = useState(""),
    [notice, setNotice] = useState(""),
    [busy, setBusy] = useState(false),
    [dirty, setDirty] = useState(false),
    [username, setUsername] = useState(""),
    [session, setSession] = useState<AdminSession | null>(null);
  const load = () =>
    api<Config>("/settings")
      .then((c) => {
        setConfig(c);
        setDraft(c.runtime);
        setDirty(false);
      })
      .catch((e) => setError(e.message));
  useEffect(() => {
    load();
    api<AdminSession>("/auth/session")
      .then((s) => {
        setUsername(s.username || "");
        setSession(s);
      })
      .catch((e) => setError(e.message));
  }, []);
  useEffect(() => {
    const warn = (e: BeforeUnloadEvent) => {
      if (dirty) {
        e.preventDefault();
        e.returnValue = "";
      }
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);
  return (
    <>
      <div className="page-heading">
        <div>
          <h1>后台设置</h1>
          <p>算法参数、推理资源和系统信息 · 仅管理员可访问</p>
        </div>
        <span className="admin-badge">
          <ShieldCheck size={15} /> {username}
        </span>
      </div>
      {error && (
        <div className="alert error-text" role="alert">
          {error}
        </div>
      )}
      {notice && (
        <div className="alert" role="status">
          {notice}
        </div>
      )}
      <Monitoring />
      <StorageStatus />
      <TrainingPanel />
      {draft && config && (
        <form
          className="admin-settings"
          onSubmit={async (e) => {
            e.preventDefault();
            setBusy(true);
            setError("");
            setNotice("");
            try {
              const saved = await api<RuntimeSettings>("/settings", {
                method: "PUT",
                body: JSON.stringify({
                  revision: draft.revision,
                  config: draft.config,
                }),
              });
              setDraft(saved);
              setDirty(false);
              setNotice(`配置 v${saved.revision} 已保存；下一轮任务自动生效。`);
            } catch (e) {
              setError((e as Error).message);
            } finally {
              setBusy(false);
            }
          }}
        >
          <div className="admin-savebar">
            <div>
              <SlidersHorizontal size={18} />
              <span>
                配置 v{draft.revision}
                <small>
                  {dirty
                    ? "有未保存更改"
                    : draft.updated_at
                      ? `${time(draft.updated_at)} UTC`
                      : "使用部署默认值"}
                </small>
              </span>
            </div>
            <div>
              <button
                type="button"
                onClick={() => {
                  setError("");
                  setNotice("");
                  load();
                }}
                disabled={busy}
              >
                <RefreshCw size={15} />
                重新载入
              </button>
              <button className="primary" disabled={busy || !dirty}>
                <Save size={15} />
                {busy ? "保存中…" : "保存配置"}
              </button>
            </div>
          </div>
          <div className="admin-settings-grid">
            {sections.map(([group, title, description, schema]) => (
              <section
                className="panel admin-section"
                data-group={group}
                key={group}
              >
                <div className="panel-head">
                  <h3>{title}</h3>
                  <span>
                    {group === "phase" || group === "picking"
                      ? "PNSN v3"
                      : group === "association"
                        ? "REAL"
                        : group === "location"
                          ? draft.config.location.method === "bayes"
                            ? "BAYES"
                            : "GRID"
                          : group === "magnitude"
                            ? "ML / DD1"
                            : group === "storage"
                              ? "STORAGE"
                              : "EDGE / LLM"}
                  </span>
                </div>
                <p className="admin-description">{description}</p>
                {group === "location" && (
                  <LocationSettings
                    values={draft.config.location}
                    registry={config.location_models}
                    onChange={(patch) => {
                      setDirty(true);
                      setNotice("");
                      setDraft({
                        ...draft,
                        config: {
                          ...draft.config,
                          location: { ...draft.config.location, ...patch },
                        },
                      });
                    }}
                  />
                )}
                <div className="admin-fields">
                  {Object.entries(draft.config[group])
                    .filter(
                      ([key]) =>
                        group !== "location" ||
                        locationFieldVisible(key, draft.config.location),
                    )
                    .map(([key, val]) => {
                      const spec =
                        config.runtime_schema.$defs[schema].properties[key];
                      return (
                        <label
                          key={key}
                          className={
                            typeof val === "string" ? "wide-field" : ""
                          }
                        >
                          {labels[key] || key}
                          {spec.type === "boolean" ? (
                            <select
                              aria-label={labels[key] || key}
                              value={String(val)}
                              onChange={(e) => {
                                setDirty(true);
                                setNotice("");
                                setDraft({
                                  ...draft,
                                  config: {
                                    ...draft.config,
                                    [group]: {
                                      ...draft.config[group],
                                      [key]: e.target.value === "true",
                                    },
                                  },
                                });
                              }}
                            >
                              <option value="false">关闭</option>
                              <option value="true">开启</option>
                            </select>
                          ) : spec.enum ? (
                            <select
                              aria-label={labels[key] || key}
                              value={
                                typeof val === "boolean" ? String(val) : val
                              }
                              onChange={(e) => {
                                setDirty(true);
                                setNotice("");
                                setDraft({
                                  ...draft,
                                  config: {
                                    ...draft.config,
                                    [group]: {
                                      ...draft.config[group],
                                      [key]: e.target.value,
                                    },
                                  },
                                });
                              }}
                            >
                              {spec.enum.map((v) => (
                                <option key={v} value={v}>
                                  {group === "magnitude"
                                    ? v || "请选择已核验的区域曲线"
                                    : group === "location"
                                      ? locationOptions[v] || v
                                      : v === "local"
                                        ? "本地小模型（默认）"
                                        : v === "cloud"
                                          ? "在线大模型"
                                          : v === "resample"
                                            ? "重采样到指定频率（默认）"
                                            : v === "native"
                                              ? "保留原始采样率，不重采样"
                                              : v === "ring"
                                                ? "循环覆盖最旧归档"
                                                : v === "pause"
                                                  ? "暂停归档，等待换盘"
                                                  : v}
                                </option>
                              ))}
                            </select>
                          ) : (
                            <input
                              aria-label={labels[key] || key}
                              type={
                                spec.type === "number" ||
                                spec.type === "integer"
                                  ? "number"
                                  : "text"
                              }
                              value={
                                typeof val === "boolean" ? String(val) : val
                              }
                              disabled={
                                group === "picking" &&
                                key === "sample_rate_hz" &&
                                draft.config.picking.sampling_mode === "native"
                              }
                              min={spec.minimum}
                              max={spec.maximum}
                              minLength={spec.minLength}
                              maxLength={spec.maxLength}
                              step={spec.type === "integer" ? "1" : "any"}
                              required={
                                !key.startsWith("cloud_") &&
                                key !== "external_mount"
                              }
                              onChange={(e) => {
                                setDirty(true);
                                setNotice("");
                                setDraft({
                                  ...draft,
                                  config: {
                                    ...draft.config,
                                    [group]: {
                                      ...draft.config[group],
                                      [key]:
                                        spec.type === "number" ||
                                        spec.type === "integer"
                                          ? e.target.value === ""
                                            ? ""
                                            : Number(e.target.value)
                                          : e.target.value,
                                    },
                                  },
                                });
                              }}
                            />
                          )}
                          {key === "window_samples" && (
                            <small>
                              支持 1024 的整数倍，包括 6144；10240
                              为推荐值。改变窗口或采样模式会重新预热缓存。
                            </small>
                          )}
                          {key === "step_samples" && (
                            <small>
                              100 Hz 下，1024 点 = 10.24
                              秒；其他采样率按实际频率换算。重叠点数 = 窗长 −
                              步长。
                            </small>
                          )}
                          {key === "sampling_mode" && (
                            <small>
                              模型按 100 Hz
                              训练。其他频率直接拾取需要核验区域精度；到时按每台实际采样率计算，原始模式不会插值或重采样。
                            </small>
                          )}
                          {key === "batch_size" && (
                            <small>
                              不同台站的同长度窗口一起计算，台站缓存和震相互不混合。批量越大，占用的内存越多。
                            </small>
                          )}
                          {key === "external_mount" && (
                            <small>
                              填写部署机器上的挂载点，例如
                              /Volumes/SeismicData。只写入其中的
                              SeismicX-waveforms
                              专用目录；硬盘未接入时不会改写到系统盘。
                            </small>
                          )}
                          {key === "external_full_mode" && (
                            <small>
                              两种模式都会告警。硬盘离线期间保留在本地循环缓冲内的数据可在重连后补写；已过期的数据无法自动找回。
                            </small>
                          )}
                          {key === "local_max_gb" && (
                            <small>
                              期限和容量至少启用一项。仅统计连续波形缓冲，不包含事件对象、数据库及备份；这些数据不会自动删除。
                            </small>
                          )}
                          {key === "broadcast_llm_provider" && (
                            <small>
                              统一用于演播解读、科普和区域摘要。在线模式使用下方接口与模型，密钥由部署环境管理。访客不能更改模型来源。
                            </small>
                          )}
                          {spec.minimum != null && (
                            <small>
                              {spec.minimum} – {spec.maximum}
                            </small>
                          )}
                        </label>
                      );
                    })}
                </div>
                {group === "system" && (
                  <p className="admin-description">
                    在线 API
                    密钥由部署环境安全配置，不向浏览器返回。在线接口已配置：
                    {config.cloud_llm.configured ? "是" : "否"}
                    。本机演播使用当前配置的本地模型解读。
                  </p>
                )}
              </section>
            ))}
          </div>
        </form>
      )}
      <Users session={session} />
      <section className="panel admin-section credentials-panel">
        <div className="panel-head">
          <h3>
            <ShieldCheck size={17} />
            我的账号
          </h3>
          <span>更新后仅撤销我的登录会话</span>
        </div>
        <form
          className="admin-credentials"
          onSubmit={async (e) => {
            e.preventDefault();
            setBusy(true);
            setError("");
            const d = new FormData(e.currentTarget);
            if (d.get("password") !== d.get("confirm")) {
              setError("两次新密码不一致");
              setBusy(false);
              return;
            }
            try {
              await api("/auth/credentials", {
                method: "PUT",
                body: JSON.stringify({
                  username: d.get("username"),
                  current_password: d.get("current_password"),
                  password: d.get("password"),
                }),
              });
              setCSRF("");
              window.dispatchEvent(new Event("seismicx-session-expired"));
            } catch (e) {
              setError((e as Error).message);
            } finally {
              setBusy(false);
            }
          }}
        >
          <label>
            用户名
            <input
              name="username"
              autoComplete="username"
              value={username}
              minLength={3}
              maxLength={64}
              pattern="[A-Za-z0-9_.\-]+"
              required
              onChange={(e) => setUsername(e.target.value)}
            />
          </label>
          <label>
            当前密码
            <input
              name="current_password"
              type="password"
              autoComplete="current-password"
              maxLength={128}
              required
            />
          </label>
          <label>
            新密码
            <input
              name="password"
              type="password"
              autoComplete="new-password"
              minLength={8}
              maxLength={128}
              placeholder="留空保留原密码"
            />
          </label>
          <label>
            确认新密码
            <input
              name="confirm"
              type="password"
              autoComplete="new-password"
              minLength={8}
              maxLength={128}
              placeholder="再次输入新密码"
            />
          </label>
          <button className="primary" disabled={busy}>
            更新账号并重新登录
          </button>
        </form>
      </section>
      <section className="panel admin-section">
        <div className="panel-head">
          <h3>部署与算法版本</h3>
        </div>
        <p className="admin-description">
          {config?.algorithms.picker} → {config?.algorithms.association} →{" "}
          {config?.algorithms.location}
          <br />
          Skill {config?.algorithms.revision.slice(0, 12)} · SeedLink{" "}
          {config?.seedlink}
        </p>
      </section>
      <Jobs jobs={jobs} />
    </>
  );
}
