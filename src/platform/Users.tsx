import { useEffect, useState } from "react";
import { UserPlus, Users as UsersIcon } from "lucide-react";
import { api, post, patch, setCSRF } from "./api";
import type { AdminSession } from "./auth";

type User = {
  id: string;
  username: string;
  role: "owner" | "admin";
  enabled: number;
  version: number;
  created_at: string;
  updated_at: string;
};
const roles = { owner: "账号管理员", admin: "业务管理员" };
export default function Users({ session }: { session: AdminSession | null }) {
  const [users, setUsers] = useState<User[]>([]),
    [editing, setEditing] = useState<User | null>(null);
  const [error, setError] = useState(""),
    [notice, setNotice] = useState(""),
    [busy, setBusy] = useState(false);
  const load = () =>
    api<{ items: User[] }>("/auth/users").then((r) => setUsers(r.items));
  useEffect(() => {
    if (session?.role === "owner") load().catch((e) => setError(e.message));
  }, [session?.role]);
  if (session?.role !== "owner") return null;
  return (
    <section className="panel admin-section user-management">
      <div className="panel-head">
        <h3>
          <UsersIcon size={17} /> 用户管理
        </h3>
        <span>{users.length} 个账号</span>
      </div>
      <p className="admin-description">
        账号管理员可以管理其他用户；业务管理员可以管理台站、复核目录和调整系统设置。密码重置、权限调整与停用会撤销该用户的登录。至少保留一位启用的账号管理员。
      </p>
      {error && (
        <p className="error-text" role="alert">
          {error}
        </p>
      )}
      {notice && (
        <p className="teal" role="status">
          {notice}
        </p>
      )}
      <div className="account-list">
        {users.map((user) => (
          <div className="account-row" key={user.id}>
            <div>
              <strong>{user.username}</strong>
              {user.id === session.user_id && <small> · 当前用户</small>}
              <p className="muted">
                {roles[user.role]} · {user.enabled ? "已启用" : "已停用"}
              </p>
            </div>
            <button
              disabled={busy}
              onClick={() => {
                setEditing(user);
                setError("");
                setNotice("");
              }}
            >
              管理 {user.username}
            </button>
          </div>
        ))}
      </div>
      {editing && (
        <form
          key={`${editing.id}:${editing.version}`}
          className="admin-credentials account-edit"
          onSubmit={async (e) => {
            e.preventDefault();
            const d = new FormData(e.currentTarget);
            setBusy(true);
            setError("");
            setNotice("");
            try {
              await patch(`/auth/users/${editing.id}`, {
                version: editing.version,
                role: d.get("role"),
                enabled: d.get("enabled") === "1",
                password: d.get("password"),
              });
              if (editing.id === session.user_id) {
                setCSRF("");
                window.dispatchEvent(new Event("seismicx-session-expired"));
                return;
              }
              setEditing(null);
              await load();
              setNotice("用户已更新，该用户需要重新登录。");
            } catch (e) {
              setError((e as Error).message);
              await load().catch(() => {});
            } finally {
              setBusy(false);
            }
          }}
        >
          <h4>管理 {editing.username}</h4>
          <label>
            用户权限
            <select name="role" defaultValue={editing.role}>
              <option value="admin">业务管理员</option>
              <option value="owner">账号管理员</option>
            </select>
          </label>
          <label>
            账号状态
            <select name="enabled" defaultValue={String(editing.enabled)}>
              <option value="1">启用</option>
              <option value="0">停用</option>
            </select>
          </label>
          <label>
            重置密码
            <input
              name="password"
              type="password"
              autoComplete="new-password"
              minLength={8}
              maxLength={128}
              placeholder="留空保留原密码"
            />
          </label>
          <button className="primary" disabled={busy}>
            保存用户设置
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => setEditing(null)}
          >
            取消
          </button>
          <small>发生修改冲突时，请取消后重新打开管理表单。</small>
        </form>
      )}
      <form
        className="admin-credentials account-create"
        onSubmit={async (e) => {
          e.preventDefault();
          const form = e.currentTarget,
            d = new FormData(form);
          setBusy(true);
          setError("");
          setNotice("");
          if (d.get("password") !== d.get("confirm")) {
            setError("两次密码不一致");
            setBusy(false);
            return;
          }
          try {
            await post("/auth/users", {
              username: d.get("username"),
              password: d.get("password"),
              role: d.get("role"),
            });
            form.reset();
            await load();
            setNotice("新用户已创建，可使用独立账号登录后台。");
          } catch (e) {
            setError((e as Error).message);
          } finally {
            setBusy(false);
          }
        }}
      >
        <h4>
          <UserPlus size={16} /> 添加用户
        </h4>
        <label>
          新用户名称
          <input
            name="username"
            autoComplete="off"
            minLength={3}
            maxLength={64}
            pattern="[A-Za-z0-9_.\-]+"
            required
          />
        </label>
        <label>
          初始密码
          <input
            name="password"
            type="password"
            autoComplete="new-password"
            minLength={8}
            maxLength={128}
            required
          />
        </label>
        <label>
          确认初始密码
          <input
            name="confirm"
            type="password"
            autoComplete="new-password"
            minLength={8}
            maxLength={128}
            required
          />
        </label>
        <label>
          新用户权限
          <select name="role" defaultValue="admin">
            <option value="admin">业务管理员</option>
            <option value="owner">账号管理员</option>
          </select>
        </label>
        <button className="primary" disabled={busy}>
          {busy ? "保存中…" : "创建用户"}
        </button>
      </form>
    </section>
  );
}
