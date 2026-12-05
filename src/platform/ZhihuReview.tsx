import { useEffect, useState } from "react";
import { api, ApiError, post } from "./api";
import type { Quake } from "./types";

type ReviewSession = { available: boolean; authenticated: boolean };
const review = "/review/zhihu";

export default function ZhihuReview({
  eventId, onConfirmed,
}: {
  eventId: string;
  onConfirmed: () => void;
}) {
  const [session, setSession] = useState<ReviewSession>();
  const [event, setEvent] = useState<Quake>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const eventPath = `/events/${encodeURIComponent(eventId)}`;
  useEffect(() => {
    const controller = new AbortController();
    Promise.all([
      api<ReviewSession>(`${review}/session`, {signal: controller.signal}),
      api<Quake>(eventPath, {signal: controller.signal}),
    ]).then(([status, current]) => {
      setSession(status);
      setEvent(current);
    }).catch((error) => {
      if (!controller.signal.aborted) setError(error.message);
    });
    return () => controller.abort();
  }, [eventPath]);

  const act = async (action: () => Promise<void>) => {
    setError("");
    setBusy(true);
    try {
      await action();
    } catch (error) {
      setError((error as Error).message);
      if (error instanceof ApiError && error.status === 401 && session) {
        setSession({...session, authenticated: false});
      }
      if (error instanceof ApiError && error.status === 409) {
        await api<Quake>(eventPath).then(setEvent).catch(() => {});
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="zhihu-review">
      {event && <h3>{event.place}</h3>}
      {error && <p className="error-text" role="alert">{error}</p>}
      {!session && !error && <p role="status">正在读取复核状态…</p>}
      {session && event?.status !== "candidate" && <p>该事件已离开待复核目录。</p>}
      {session && event?.status === "candidate" && (
        session.available ? session.authenticated ? (
          <form onSubmit={(e) => {
            e.preventDefault();
            const reason = String(new FormData(e.currentTarget).get("reason")).trim();
            void act(async () => {
              await post(`${review}${eventPath}/confirm`, {version: event.version, reason});
              onConfirmed();
            });
          }}>
            <p>确认后，事件将标记为「已复核」。</p>
            <label>
              确认依据
              <textarea name="reason" minLength={2} maxLength={500} required disabled={busy} />
            </label>
            <div className="zhihu-review-actions">
              <button type="submit" className="primary" disabled={busy}>确认目录事件</button>
              <button type="button" disabled={busy} onClick={() => void act(async () => {
                await post(`${review}/logout`);
                setSession({...session, authenticated: false});
              })}>退出知乎登录</button>
            </div>
          </form>
        ) : (
          <button className="primary" disabled={busy} onClick={() => void act(async () => {
            const {authorization_url} = await post<{authorization_url: string}>(`${review}/start`, {event_id: eventId});
            window.location.assign(authorization_url);
          })}>使用知乎账号登录</button>
        ) : <p>知乎登录等待开放平台回调配置。</p>
      )}
    </div>
  );
}
