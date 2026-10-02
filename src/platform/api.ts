export async function api<T>(
  path: string,
  options: RequestInit = {},
): Promise<T> {
  const token = sessionStorage.getItem("seismicx-token");
  const response = await fetch("/api" + path, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...options.headers,
    },
  });
  if (!response.ok) {
    const error = await response
      .json()
      .catch(() => ({ detail: response.statusText }));
    throw new Error(
      typeof error.detail === "string"
        ? error.detail
        : JSON.stringify(error.detail),
    );
  }
  return response.json();
}
export const post = <T>(path: string, body: unknown = {}) =>
  api<T>(path, { method: "POST", body: JSON.stringify(body) });
export const patch = <T>(path: string, body: unknown) =>
  api<T>(path, { method: "PATCH", body: JSON.stringify(body) });
export function time(value: string | undefined) {
  return value
    ? new Date(value)
        .toISOString()
        .replace("T", " ")
        .replace(/\.\d+Z$/, "")
    : "—";
}
export function value(n: number | null | undefined, digits = 1) {
  return n == null ? "—" : n.toFixed(digits);
}
export const labels: Record<string, string> = {
  online: "在线",
  disabled: "未订阅",
  waiting: "待收数",
  stale: "数据延迟",
  candidate: "待复核",
  reviewed: "已复核",
  external: "外部目录",
  manual: "人工录入",
  rejected: "已排除",
  queued: "排队中",
  running: "处理中",
  completed: "已完成",
  failed: "失败",
};
export async function download(path: string, filename: string) {
  const token = sessionStorage.getItem("seismicx-token");
  const response = await fetch("/api" + path, {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  });
  if (!response.ok) throw new Error("目录导出失败");
  const url = URL.createObjectURL(await response.blob());
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
