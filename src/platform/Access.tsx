import { useState } from "react";
import { Radio, KeyRound, ArrowRight } from "lucide-react";
import { api } from "./api";
export default function Access({ onReady }: { onReady: () => void }) {
  const [token, setToken] = useState(""),
    [error, setError] = useState(""),
    [busy, setBusy] = useState(false);
  return (
    <div className="access-screen">
      <section className="panel access-panel">
        <Radio size={34} className="teal" />
        <h1>SeismicX 边缘推理平台</h1>
        <p className="muted">实时台站 · NPU 震相检测 · 智能编目</p>
        <form
          onSubmit={async (e) => {
            e.preventDefault();
            setBusy(true);
            sessionStorage.setItem("seismicx-token", token);
            try {
              await api("/overview");
              onReady();
            } catch {
              sessionStorage.removeItem("seismicx-token");
              setError("访问口令不正确或服务暂不可达");
            } finally {
              setBusy(false);
            }
          }}
        >
          <label>
            <KeyRound size={15} /> 访问口令
            <input
              type="password"
              autoComplete="current-password"
              required
              value={token}
              onChange={(e) => setToken(e.target.value)}
            />
          </label>
          {error && <p className="error-text">{error}</p>}
          <button className="primary" disabled={busy}>
            {busy ? "连接中…" : "进入工作台"}
            <ArrowRight size={16} />
          </button>
        </form>
        <small className="muted">口令仅保留在当前浏览器会话。</small>
      </section>
    </div>
  );
}
