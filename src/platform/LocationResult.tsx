import { value } from "./api";
interface Result {
  model_name: string;
  coordinate_mode: string;
  coordinate_mean: number[];
  coordinate_units: string[];
  horizontal_width90_km: number;
  depth_width90_km: number;
  rhat_split: (number | null)[];
  used_picks: number;
  excluded_picks: number;
  retained_draws: number;
}
export default function LocationResult({ provenance }: { provenance: string }) {
  let result: Result | undefined;
  try {
    result = JSON.parse(provenance || "{}").location;
  } catch {
    return null;
  }
  if (!result) return null;
  return (
    <section aria-label="贝叶斯定位诊断" className="bayes-result">
      <h4>Bayes Location · {result.model_name}</h4>
      <dl className="public-location">
        <dt>模型坐标</dt>
        <dd>
          {result.coordinate_mode === "geographic"
            ? "经度 / 纬度 / 深度"
            : "X / Y / 深度"}
        </dd>
        <dt>后验均值</dt>
        <dd>
          {result.coordinate_mean
            .map((v, i) => `${value(v, 4)} ${result!.coordinate_units[i]}`)
            .join(" / ")}
        </dd>
        <dt>水平 / 深度 90% 全宽</dt>
        <dd>
          {value(result.horizontal_width90_km, 2)} /{" "}
          {value(result.depth_width90_km, 2)} km
        </dd>
        <dt>经典 split R-hat</dt>
        <dd>
          {result.rhat_split
            .map((x) => (x === null ? "不可用" : value(x, 3)))
            .join(" / ")}
        </dd>
        <dt>所用 / 未选震相</dt>
        <dd>
          {result.used_picks} / {result.excluded_picks}
        </dd>
        <dt>保留样本</dt>
        <dd>{result.retained_draws}</dd>
      </dl>
      <p className="muted">
        90%
        为边缘区间全宽；经纬度模式的水平公里全宽是局部换算值。链间一致不代表已探索所有可能震源。
      </p>
    </section>
  );
}
