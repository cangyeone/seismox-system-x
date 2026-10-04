import { useEffect, useState } from "react";
import { HardDrive } from "lucide-react";
import { api } from "./api";
type DiskStatus = {
  checked_at?: number;
  used_bytes?: number;
  free_bytes?: number;
  deleted_files?: number;
  enabled?: boolean;
  state?: string;
  error?: string | null;
  pending_files?: number;
  unarchived_expired_files?: number;
};
const size = (value?: number) => value == null ? "等待检查" : `${(value / 1024 ** 3).toFixed(2)} GiB`;
export default function StorageStatus() {
  const [status, setStatus] = useState<{ local?: DiskStatus; external?: DiskStatus } | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const value = await api<{ storage: { local?: DiskStatus; external?: DiskStatus } }>("/admin/pipeline", { signal: abort.signal });
        if (!abort.signal.aborted) { setStatus(value.storage); setError(""); }
      } catch (e) { if (!abort.signal.aborted) setError((e as Error).message); }
      if (!abort.signal.aborted) timer = setTimeout(poll, 15000);
    };
    void poll();
    return () => { abort.abort(); clearTimeout(timer); };
  }, []);
  return <section className="panel storage-status" aria-label="波形存储状态">
    <div className="panel-head"><h3><HardDrive size={17} /> 波形存储</h3><span>每 15 秒更新</span></div>
    {error && <p role="alert" className="error-text">{error} · 当前无法确认存储状态</p>}
    <div className="storage-status-grid">
      <div><strong>本地循环缓冲</strong><p>波形占用 {size(status?.local?.used_bytes)}</p><p>磁盘剩余 {size(status?.local?.free_bytes)}</p><small>上轮清理 {status?.local?.deleted_files ?? 0} 个文件</small>
        {status?.local?.checked_at && Date.now()/1000 - status.local.checked_at > 180 && <p role="alert">本地存储检查已过期，请查看运行告警。</p>}
        {status?.local?.error && <p role="alert" className="error-text">{status.local.error}</p>}
        {!!status?.local?.unarchived_expired_files && <p role="alert">累计 {status.local.unarchived_expired_files} 个文件在外部归档完成前已超过本地保留策略，请检查硬盘或增加缓冲。</p>}
      </div>
      <div><strong>外部硬盘归档</strong><p>{({ disabled: "未启用", ready: "已连接 · 正在归档", warning: "空间预警", waiting: "等待磁盘恢复" } as Record<string, string>)[status?.external?.state || ""] || "等待检查"}</p>
        {status?.external?.enabled && <><p>归档占用 {size(status.external.used_bytes)} · 剩余 {size(status.external.free_bytes)}</p><small>待归档 {status.external.pending_files ?? "—"} 个文件 · 不设时间期限</small></>}
        {status?.external?.enabled && Date.now()/1000 - (status.external.checked_at || 0) > 180 && <p role="alert">外部存储检查已过期，请查看归档进程。</p>}
        {status?.external?.error && <p role="alert" className="error-text">{status.external.error}</p>}
      </div>
    </div>
  </section>;
}
