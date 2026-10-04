export type LocationValues = Record<string, string | number | boolean>;
export interface LocationModel {
  id: string;
  name: string;
  sha256: string;
  contract: {
    coordinate_mode: "geographic" | "projected";
    source_bounds: number[][];
    receiver_bounds: number[][];
    phase_definition: string;
    projection: null | {
      kind: string;
      lon0: number;
      lat0: number;
      zone: number;
      south: boolean;
      x_offset_km: number;
      y_offset_km: number;
    };
  };
}
export interface LocationRegistry {
  engine: {
    installed: boolean;
    projection_available: boolean;
    revision: string;
  };
  models: LocationModel[];
}
export const locationLabels: Record<string, string> = {
  method: "定位算法",
  coordinate_mode: "走时模型坐标类型",
  geographic_model_id: "经纬度走时模型",
  projected_model_id: "投影公里走时模型",
  projection_kind: "投影方式",
  projection_lon0: "中央经度 / °",
  projection_lat0: "中央纬度 / °",
  projection_zone: "UTM 分区",
  projection_south: "UTM 南半球",
  projection_x_offset_km: "投影 X 偏移 / km",
  projection_y_offset_km: "投影 Y 偏移 / km",
  phase_policy: "P/S 震相转换策略",
  device: "定位计算设备",
  residual_model: "残差分布",
  samples: "每链总采样步数",
  burn: "预热步数",
  thin: "保留采样间隔",
  chains: "独立链数量",
  pool_size: "初始化候选数",
  refine_top: "精修候选数",
  init_steps: "初始化优化步数",
  proposal_km: "初始提议尺度 / km",
  student_nu: "Student-t 自由度",
  seed: "随机种子",
};
export const locationOptions: Record<string, string> = {
  grid: "原有网格定位",
  bayes: "Bayes Location 贝叶斯定位",
  geographic: "经纬度独立模型（° / ° / km）",
  projected: "投影独立模型（km / km / km）",
  AEQD: "AEQD 等距方位投影",
  UTM: "UTM 投影",
  ps_only: "仅接受明确的 P / S 震相",
  first_arrival: "每台选择 P 族 / S 族最早到时",
  cpu: "CPU",
  mps: "Apple Metal",
  cuda: "NVIDIA CUDA",
  gaussian: "高斯",
  student_t: "Student-t",
  student_t_z: "Student-t + 异常震相混合",
};
const gridFields = new Set([
  "pad_degree",
  "grid_lat",
  "grid_lon",
  "grid_depth",
  "origin_time_pad",
]);
export function locationFieldVisible(key: string, values: LocationValues) {
  if (key === "geographic_model_id" || key === "projected_model_id")
    return false;
  if (values.method !== "bayes")
    return !Object.hasOwn(locationLabels, key) || key === "method";
  if (gridFields.has(key)) return false;
  if (!key.startsWith("projection_")) return true;
  if (values.coordinate_mode !== "projected") return false;
  if (["projection_lon0", "projection_lat0"].includes(key))
    return values.projection_kind === "AEQD";
  if (["projection_zone", "projection_south"].includes(key))
    return values.projection_kind === "UTM";
  return true;
}
export default function LocationSettings({
  values,
  registry,
  onChange,
}: {
  values: LocationValues;
  registry?: LocationRegistry;
  onChange: (patch: LocationValues) => void;
}) {
  if (values.method !== "bayes")
    return (
      <p className="admin-description">
        可切换至 Bayes Location；需要先导入经过区域验证的独立走时模型。P/S
        常速参数仍用于 REAL 关联。
      </p>
    );
  const models = registry?.models || [];
  const selected = models.find(
    (m) => m.id === values[`${values.coordinate_mode}_model_id`],
  );
  return (
    <div className="location-model-settings">
      {(!registry?.engine.installed ||
        !registry.engine.projection_available) && (
        <p role="status" className="alert">
          贝叶斯定位依赖尚未安装，请由部署管理员安装定位组件。
        </p>
      )}
      <div className="admin-fields">
        {(["geographic", "projected"] as const).map((mode) => (
          <label className="wide-field" key={mode}>
            {locationLabels[`${mode}_model_id`]}
            <select
              aria-label={locationLabels[`${mode}_model_id`]}
              value={String(values[`${mode}_model_id`] || "")}
              onChange={(e) =>
                onChange({ [`${mode}_model_id`]: e.target.value })
              }
            >
              <option value="">请选择已导入模型</option>
              {models
                .filter((m) => m.contract.coordinate_mode === mode)
                .map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.name} · {m.id}
                  </option>
                ))}
            </select>
          </label>
        ))}
      </div>
      {!models.length && (
        <p className="alert">
          尚无已导入走时模型。请先用区域数据训练或导入兼容权重；两种坐标类型各自使用独立模型。
        </p>
      )}
      {selected && (
        <div className="admin-description">
          <p>
            当前模型：{selected.name} ·{" "}
            {selected.contract.coordinate_mode === "geographic"
              ? "经度、纬度、深度"
              : "x、y、深度"}{" "}
            · 深度正向下、相对平均海平面。
          </p>
          <p>
            震源范围：
            {selected.contract.source_bounds
              .map(
                (b, i) =>
                  `${b[0]} 至 ${b[1]} ${i < 2 && selected.contract.coordinate_mode === "geographic" ? "°" : "km"}`,
              )
              .join(" / ")}
          </p>
          <p>
            权重 SHA-256：
            <span className="mono">{selected.sha256.slice(0, 16)}…</span> ·{" "}
            {selected.contract.phase_definition === "first_arrival"
              ? "P/S 首波模型"
              : "未声明首波，只接受 P/S"}
          </p>
          {selected.contract.projection && (
            <button
              type="button"
              onClick={() =>
                onChange(
                  Object.fromEntries(
                    Object.entries(selected.contract.projection!).map(
                      ([k, v]) => [`projection_${k}`, v],
                    ),
                  ),
                )
              }
            >
              填入该模型的投影参数
            </button>
          )}
        </div>
      )}
      <p className="admin-description">
        投影参数必须与训练时一致。公里坐标 = 投影米坐标 ÷ 1000 −
        对应偏移；参数不匹配会拒绝保存。首波策略会记录所用震相及未选震相数，不改写原始标注。
      </p>
    </div>
  );
}
