import { useEffect, useState } from "react";
import { ShieldCheck, ArrowRight, ArrowLeft } from "lucide-react";
import { api, post, setCSRF } from "./api";
import type { AdminSession } from "./auth";
export default function Access({
  onReady,
  onBack,
  review = false,
}: {
  onReady: (session: AdminSession) => void;
  onBack: () => void;
  review?: boolean;
}) {
  const [username, setUsername] = useState(""),
    [password, setPassword] = useState(""),
    [error, setError] = useState(""),
    [busy, setBusy] = useState(false),
    [initialized, setInitialized] = useState<boolean | null>(null),
    [token, setToken] = useState(""),
    [confirm, setConfirm] = useState(""),
    [notice, setNotice] = useState("");
  const refresh = () =>
    api<{ initialized: boolean }>("/auth/setup-status").then((s) =>
      setInitialized(s.initialized),
    );
  useEffect(() => {
    refresh().catch((e) => setError(e.message));
  }, []);
  return (
    <div className="admin-access">
      <section className="panel access-panel">
        <ShieldCheck size={34} className="teal" />
        <h1>{initialized === false ? "首次部署初始化" : review ? "人工复核登录" : "后台管理"}</h1>
        <p className="muted">
          {initialized === false
            ? "使用服务器生成的一次性初始化码，创建首位账号管理员。初始化后即可添加其他用户。"
            : review ? "登录后可提交人工确认与校正。" : "登录后管理算法参数、台站与地震目录。"}
        </p>
        {initialized === false && (
          <p className="muted">
            初始化码有效期 30 分钟，由部署人员在服务器运行{" "}
            <code>python scripts/admin_account.py setup-token</code> 获取。
          </p>
        )}
        {notice && (
          <p role="status" className="teal">
            {notice}
          </p>
        )}
        <form
          onSubmit={async (e) => {
            e.preventDefault();
            setBusy(true);
            setError("");
            try {
              if (initialized === false) {
                if (password !== confirm) throw new Error("两次密码不一致");
                await post("/auth/setup", { username, password, token });
                setToken("");
                setPassword("");
                setConfirm("");
                setInitialized(true);
                setNotice("首位账号管理员已创建，请使用刚设置的账号登录。");
                return;
              }
              const session = await post<AdminSession>("/auth/login", {
                username,
                password,
              });
              setCSRF(session.csrf || "");
              setPassword("");
              onReady(session);
            } catch (e) {
              setError((e as Error).message);
              await refresh().catch(() => {});
            } finally {
              setBusy(false);
            }
          }}
        >
          {initialized === false && (
            <label>
              一次性初始化码
              <input
                type="password"
                autoComplete="off"
                value={token}
                onChange={(e) => setToken(e.target.value)}
                required
                maxLength={128}
              />
            </label>
          )}
          <label>
            用户名
            <input
              autoComplete="username"
              minLength={initialized === false ? 3 : undefined}
              pattern={initialized === false ? "[A-Za-z0-9_.\\-]+" : undefined}
              required
              maxLength={64}
              value={username}
              onChange={(e) => setUsername(e.target.value)}
            />
          </label>
          <label>
            密码
            <input
              type="password"
              autoComplete={
                initialized === false ? "new-password" : "current-password"
              }
              minLength={initialized === false ? 8 : undefined}
              required
              maxLength={128}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          </label>
          {initialized === false && (
            <label>
              确认密码
              <input
                type="password"
                autoComplete="new-password"
                value={confirm}
                onChange={(e) => setConfirm(e.target.value)}
                required
                minLength={8}
                maxLength={128}
              />
            </label>
          )}
          {error && (
            <p className="error-text" role="alert">
              {error}
            </p>
          )}
          <button className="primary" disabled={busy || initialized === null}>
            {busy
              ? "处理中…"
              : initialized === null
                ? "检查初始化状态…"
                : initialized === false
                  ? "创建首位管理员"
                  : "登录后台"}
            <ArrowRight size={16} />
          </button>
        </form>
        {error && initialized === null && (
          <button
            onClick={() => {
              setError("");
              refresh().catch((e) => setError(e.message));
            }}
          >
            重新检查连接
          </button>
        )}
        <button onClick={onBack}>
          <ArrowLeft size={15} />
          返回公开监测
        </button>
        <small className="muted">公开台站、目录与动画无需登录。</small>
      </section>
    </div>
  );
}
