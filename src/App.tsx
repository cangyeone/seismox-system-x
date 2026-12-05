import { AdminContext, type AdminSession } from "./platform/auth";
import { version } from "../package.json";
import { setCSRF } from "./platform/api";
import StationsPage from "./platform/StationsPage";
import OverviewPage from "./platform/OverviewPage";
import EdgePage from "./platform/Edge";
import Access from "./platform/Access";
import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import { useBroadcast } from "./platform/broadcastState";
import "./platform/broadcast/broadcast.css";
const BroadcastStage = lazy(() => import("./platform/broadcast/Stage"));
import {
  Activity,
  Radio,
  Table2,
  CheckSquare,
  History,
  ChartNoAxesCombined,
  Database,
  RefreshCw,
  ArrowRight,
  Plus,
  Download,
  Search,
  Play,
  Clock,
  LogOut,
  Moon,
  Sun,
  X,
  Signal,
  Cpu,
  Gauge,
} from "lucide-react";
import type { Quake, Station, Overview, Job } from "./platform/types";
import { api, ApiError, post, patch, time, value, download } from "./platform/api";
import { Badge, Empty, Modal } from "./platform/ui";
import WorldMap from "./platform/Map";
import { CatalogTable } from "./platform/Catalog";
import { EventForm, StationForm, DetectionForm } from "./platform/Forms";
import EventDetail from "./platform/EventDetail";
import AnalysisPage from "./platform/Analysis";
import LiveStation from "./platform/LiveStation";
import SettingsPage, { Jobs } from "./platform/Settings";
import SystemProfile, { type SystemData } from "./platform/SystemProfile";
import ZhihuReview from "./platform/ZhihuReview";
const navigation = [
  { id: "overview", label: "监测总览", icon: Activity },
  { id: "stations", label: "台站分布", icon: Radio },
  { id: "edge", label: "边缘推理", icon: Cpu },
  { id: "catalog", label: "地震目录", icon: Table2 },
  { id: "review", label: "人工复核", icon: CheckSquare },
  { id: "history", label: "历史监测", icon: History },
  { id: "analysis", label: "智能解读", icon: ChartNoAxesCombined },
  { id: "system", label: "系统信息", icon: Gauge },
  { id: "settings", label: "后台管理", icon: Database },
];
const themeKey = "seismicx-color-theme";
type Dashboard = {
  overview?: Overview;
  stations?: Station[];
  events?: { items: Quake[]; total: number };
  profile?: SystemData;
  updated_at: Record<string, string>;
  delayed: string[];
};
function loadTheme(): "dark" | "light" {
  try {
    return localStorage.getItem(themeKey) === "light" ? "light" : "dark";
  } catch {
    return "dark";
  }
}
export default function App() {
  const [theme, setTheme] = useState(loadTheme);
  const toggleTheme = () => setTheme((current) => current === "dark" ? "light" : "dark");
  useLayoutEffect(() => {
    document.documentElement.dataset.theme = theme;
    try {
      localStorage.setItem(themeKey, theme);
    } catch {
      // The theme still applies when the browser blocks persistent storage.
    }
  }, [theme]);
  const [session, setSession] = useState<AdminSession>({
    authenticated: false,
  });
  const admin = session.authenticated;
  const broadcast = useBroadcast(false);
  useEffect(() => {
    api<AdminSession>("/auth/session")
      .then((s) => {
        setSession(s);
        setCSRF(s.csrf || "");
      })
      .catch(() => {});
    const expired = () => {
      setSession({ authenticated: false });
      setCSRF("");
      setModal("");
    };
    window.addEventListener("seismicx-session-expired", expired);
    return () =>
      window.removeEventListener("seismicx-session-expired", expired);
  }, []);
  const logout = async () => {
    try {
      await post("/auth/logout");
      setSession({ authenticated: false });
      setCSRF("");
      setModal("");
      setSelected(null);
      navigate("overview");
    } catch (e) {
      setError((e as Error).message);
    }
  };
  const [liveStation, setLiveStation] = useState<Station | null>(null);
  const [reviewReturn] = useState(() => new URLSearchParams(location.search));
  const reviewEvent = reviewReturn.get("review_event");
  const reviewError = reviewReturn.get("review_error");
  const [page, setPage] = useState(
      location.pathname === "/admin" ? "settings" : reviewEvent ? "review" : "overview",
    ),
    [events, setEvents] = useState<Quake[]>([]),
    [stations, setStations] = useState<Station[]>([]),
    [overview, setOverview] = useState<Overview | null>(null),
    [profile, setProfile] = useState<SystemData | null>(null),
    [jobs, setJobs] = useState<Job[]>([]),
    [selected, setSelected] = useState<string | null>(reviewEvent),
    [error, setError] = useState(reviewError === "state"
      ? "知乎登录回调未能验证，请从待复核事件重新登录。"
      : reviewError === "authorization" ? "知乎授权未完成，请重新登录。" : ""),
    [dataError, setDataError] = useState(""),
    [notice, setNotice] = useState(""),
    [refreshing, setRefreshing] = useState(false),
    [modal, setModal] = useState(reviewEvent ? "review-login" : ""),
    [query, setQuery] = useState(""),
    [source, setSource] = useState("all"),
    [status, setStatus] = useState("all"),
    [qualityFilter, setQualityFilter] = useState("all"),
    [eventType, setEventType] = useState("all"),
    [selectedStations, setSelectedStations] = useState<string[]>([]),
    [clock, setClock] = useState(new Date()),
    [total, setTotal] = useState(0),
    [offset, setOffset] = useState(0);
  const requestVersion = useRef(0);
  useEffect(() => {
    if (reviewEvent || reviewError) history.replaceState(null, "", location.pathname);
  }, [reviewEvent, reviewError]);
  const reload = useCallback(async (signal = AbortSignal.timeout(12000)) => {
    const version = ++requestVersion.current;
    if (page === "overview" || page === "system") {
      try {
        const data = await api<Dashboard>("/dashboard", { signal });
        if (signal.aborted || version !== requestVersion.current) return;
        if (data.overview) setOverview(data.overview);
        if (data.profile) setProfile(data.profile);
        if (page === "overview" && data.stations) setStations(data.stations);
        if (page === "overview" && data.events) {
          setEvents(data.events.items);
          setTotal(data.events.total);
        }
        const relevant = data.delayed.filter((key) => page === "overview" ? key !== "profile" : key === "profile" || key === "overview");
        const oldest = relevant.map((key) => data.updated_at[key]).filter(Boolean).sort()[0];
        setDataError(relevant.length
          ? oldest ? `监测数据更新延迟 · 最近可用记录 ${time(oldest)} UTC` : "正在同步监测数据…"
          : "");
        return;
      } catch (error) {
        if (!(error instanceof ApiError && error.status === 404)) {
          if (signal.reason?.name !== "AbortError" && version === requestVersion.current) {
            setDataError("监测数据更新延迟，正在重新连接…");
          }
          return;
        }
        if (page !== "overview") {
          const [metrics, status] = await Promise.allSettled([api<SystemData>("/system/profile", { signal }), api<Overview>("/overview", { signal })]);
          if (signal.aborted || version !== requestVersion.current) return;
          if (metrics.status === "fulfilled") setProfile(metrics.value);
          if (status.status === "fulfilled") setOverview(status.value);
          return;
        }
      }
    }
    const [e, s, o, j] = await Promise.allSettled([
      (["overview", "catalog", "review"].includes(page) || (admin && page === "history")) ? api<{ items: Quake[]; total: number }>(
        `/events?limit=200&offset=${offset}&q=${encodeURIComponent(query)}&source=${source}&status=${page === "review" ? "candidate" : status}&monitored=${page === "history"}&quality=${qualityFilter}&event_type=${eventType}`,
        { signal },
      ) : Promise.resolve(null),
      ["overview", "stations"].includes(page) ? api<Station[]>("/stations", { signal }) : Promise.resolve(null),
      page === "overview" ? api<Overview>("/overview", { signal }) : Promise.resolve(null),
      admin && (page === "settings" || page === "review")
        ? api<Job[]>("/jobs", { signal })
        : Promise.resolve(null),
    ]);
    if (version !== requestVersion.current || signal.reason?.name === "AbortError") return;
    if (e.status === "fulfilled" && e.value) {
      setEvents(e.value.items);
      setTotal(e.value.total);
    }
    if (s.status === "fulfilled" && s.value) setStations(s.value);
    if (o.status === "fulfilled" && o.value) setOverview(o.value);
    if (j.status === "fulfilled" && j.value) setJobs(j.value);
    const missing = [e, s, o, j].flatMap((result, index) =>
      result.status === "rejected" ? [["目录", "台站", "总览", "识别任务"][index]] : [],
    );
    setDataError(missing.length ? `${missing.join("、")}暂时无法刷新，正在重试。` : "");
  }, [page, query, source, status, offset, admin, qualityFilter, eventType]);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      await reload(AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]));
      if (!controller.signal.aborted) timer = setTimeout(poll, 8000);
    };
    void poll();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [reload]);
  useEffect(() => {
    const timer = setInterval(() => setClock(new Date()), 1000);
    return () => clearInterval(timer);
  }, []);
  const navigate = (id: string) => {
    setPage(id);
    history.replaceState(null, "", id === "settings" ? "/admin" : "/");
    if (id === "settings") broadcast.setMode("fixed");
    setEvents([]);
    setTotal(0);
    setSelected(null);
    setQuery("");
    setSource("all");
    setStatus("all");
    setOffset(0);
    setNotice("");
    setDataError("");
  };
  const onSelect = (e: Quake) => {
    setSelected(e.id);
    setNotice("");
  };
  const sync = async () => {
    setRefreshing(true);
    try {
      if (admin) {
        await post("/sync");
        setNotice("数据同步已排队，完成后自动刷新。");
      }
      await reload();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setRefreshing(false);
    }
  };
  const toggleStation = async (s: Station) => {
    try {
      await patch(`/stations/${encodeURIComponent(s.id)}`, {
        network: s.network,
        station: s.station,
        location: s.location,
        channel: s.channel,
        latitude: s.latitude,
        longitude: s.longitude,
        elevation_m: s.elevation_m,
        name: s.name,
        provider: s.provider,
        enabled: !s.enabled,
      });
      reload();
    } catch (e) {
      setError((e as Error).message);
    }
  };
  const fresh = (stamp: string | undefined) =>
    stamp && Date.now() - new Date(stamp).getTime() < 30000;
  const filteredStations = stations.filter((s) =>
    (s.id + s.name + s.provider).toLowerCase().includes(query.toLowerCase()),
  );
  const clockIso = clock.toISOString();
  const clockText = time(clockIso);
  return (
    <AdminContext.Provider value={admin}>
      <div
        className="app-shell"
        inert={broadcast.mode === "tour" ? true : undefined}
        aria-hidden={broadcast.mode === "tour" ? true : undefined}
      >
        <header className="workbench-header">
          <div className="brand" title={`SeismicX v${version}`}>
            观澜 <small>SEISMIC X</small>
          </div>
          <nav className="workbench-navigation" aria-label="主导航">
            {navigation
              .filter(
                (n) => admin || !["edge", "history"].includes(n.id),
              )
              .map(({ id, label, icon: Icon }) => (
                <button
                  key={id}
                  className={page === id ? "active" : ""}
                  aria-current={page === id ? "page" : undefined}
                  onClick={() => navigate(id)}
                >
                  <Icon size={19} />
                  {label}
                  {id === "review" && !!overview?.candidates && (
                    <em>{overview.candidates}</em>
                  )}
                </button>
              ))}
          </nav>
          <div className="workbench-tools">
            {admin && (
              <button
                onClick={logout}
                aria-label="退出后台"
                title={`退出后台 · ${session.username}`}
              >
                <LogOut size={15} />
                <span>退出后台</span>
              </button>
            )}
            <time className="utc" dateTime={clockIso} title={`${clockText} UTC`}>
              <span className="utc-date">{clockText.slice(0, 11)}</span>
              {clockText.slice(11)} UTC
            </time>
            <button onClick={sync} disabled={refreshing} aria-label="刷新数据" title="刷新数据">
              <RefreshCw size={15} className={refreshing ? "spin" : ""} />
              <span>刷新数据</span>
            </button>
            <button
              aria-label={theme === "dark" ? "切换浅色主题" : "切换深色主题"}
              title={theme === "dark" ? "切换浅色主题" : "切换深色主题"}
              onClick={toggleTheme}
            >
              {theme === "dark" ? <Sun size={16} /> : <Moon size={16} />}
              <span>{theme === "dark" ? "浅色主题" : "深色主题"}</span>
            </button>
          </div>
        </header>
        <div className="main-shell">
          <main>
            {dataError && <div className="alert" role="status">{dataError}</div>}
            {error && (
              <div className="alert error-text">
                {error}
                {error.includes("令牌") && (
                  <button onClick={() => navigate("settings")}>设置令牌</button>
                )}
              </div>
            )}
            {notice && (
              <div className="alert">
                <span>{notice}</span>
                <button
                  className="icon-button"
                  aria-label="关闭提示"
                  onClick={() => setNotice("")}
                >
                  <X size={15} />
                </button>
              </div>
            )}
            {!admin &&
            ["settings", "edge", "history"].includes(page) ? (
              <Access
                onReady={(s) => {
                  setSession(s);
                  setPage("settings");
                  setError("");
                }}
                onBack={() => navigate("overview")}
              />
            ) : selected ? (
              <EventDetail
                key={`${selected}-${admin}`}
                id={selected}
                onBack={() => setSelected(null)}
                onChange={reload}
                onRequestReview={() => setModal("review-login")}
              />
            ) : (
              <>
                {page === "overview" && (
                  <OverviewPage
                    broadcast={broadcast}
                    overview={overview}
                    events={events}
                    stations={stations}
                    navigate={navigate}
                    onSelect={onSelect}
                    setQuery={setQuery}
                    theme={theme}
                    onToggleTheme={toggleTheme}
                  />
                )}
                {page === "edge" && <EdgePage />}
                {page === "stations" && (
                  <StationsPage
                    stations={stations}
                    filteredStations={filteredStations}
                    selectedStations={selectedStations}
                    setSelectedStations={setSelectedStations}
                    query={query}
                    setQuery={setQuery}
                    setModal={setModal}
                    onSelect={onSelect}
                    setLiveStation={setLiveStation}
                    toggleStation={toggleStation}
                  />
                )}
                {["catalog", "review", "history"].includes(page) && (
                  <>
                    <div className="page-heading">
                      <div>
                        <h1>
                          {page === "catalog"
                            ? "地震目录"
                            : page === "review"
                              ? "人工复核"
                              : "历史地震监测"}
                        </h1>
                        <p>
                          {page === "review"
                            ? "校正震相与震级，检查定位质量，形成可追溯的地震目录"
                            : page === "history"
                              ? "录入已知地震，回放历史波形，复查检测与定位结果"
                              : "外部参考目录与自动检测结果保留独立来源"}
                        </p>
                      </div>
                      {admin && (
                        <button onClick={() => setModal("event")}>
                          <Plus size={15} />
                          录入地震
                        </button>
                      )}
                      <button
                        className="primary"
                        onClick={() =>
                          download(
                            `/catalog/export?monitored=${page === "history"}&q=${encodeURIComponent(query)}&source=${source}&status=${page === "review" ? "candidate" : status}&quality=${qualityFilter}&event_type=${eventType}`,
                            "seismicx-catalog.csv",
                          ).catch((e) => setError(e.message))
                        }
                      >
                        <Download size={15} />
                        导出 CSV
                      </button>
                      <button
                        onClick={() =>
                          download(
                            `/catalog/export?format=quakeml&monitored=${page === "history"}&q=${encodeURIComponent(query)}&source=${source}&status=${page === "review" ? "candidate" : status}&quality=${qualityFilter}&event_type=${eventType}`,
                            "seismicx-catalog.xml",
                          ).catch((e) => setError(e.message))
                        }
                      >
                        QuakeML
                      </button>
                    </div>
                    <div className="filterbar">
                      <div className="search">
                        <Search size={16} />
                        <input
                          value={query}
                          onChange={(e) => {
                            setQuery(e.target.value);
                            setOffset(0);
                          }}
                          placeholder="搜索地点或事件编号"
                        />
                      </div>
                      <select
                        value={source}
                        onChange={(e) => {
                          setSource(e.target.value);
                          setOffset(0);
                        }}
                      >
                        <option value="all">全部来源</option>
                        <option value="USGS">USGS 参考目录</option>
                        <option value="SeismicX">SeismicX 检测</option>
                        <option value="manual">人工录入</option>
                      </select>
                      {page !== "review" && (
                        <select
                          value={status}
                          onChange={(e) => {
                            setStatus(e.target.value);
                            setOffset(0);
                          }}
                        >
                          <option value="all">全部状态</option>
                          <option value="reviewed">已复核</option>
                          <option value="candidate">待复核</option>
                          <option value="external">外部目录</option>
                        </select>
                      )}
                      <span>共 {total} 个事件</span>
                      <select
                        aria-label="目录质量筛选"
                        value={qualityFilter}
                        onChange={(e) => {
                          setQualityFilter(e.target.value);
                          setOffset(0);
                        }}
                      >
                        <option value="all">全部质量</option>
                        <option value="pass">通过自动门槛</option>
                        <option value="needs_review">质量需复核</option>
                        <option value="insufficient">台站证据不足</option>
                      </select>
                      <select
                        aria-label="事件类型筛选"
                        value={eventType}
                        onChange={(e) => {
                          setEventType(e.target.value);
                          setOffset(0);
                        }}
                      >
                        <option value="all">全部类型</option>
                        <option value="unknown">未分类</option>
                        <option value="earthquake">地震</option>
                        <option value="blast">爆破</option>
                        <option value="noise">噪声</option>
                        <option value="landslide">滑坡相关事件</option>
                        <option value="other">其他</option>
                      </select>
                    </div>
                    <section className="panel">
                      <CatalogTable events={events} onSelect={onSelect} />
                    </section>
                    <div className="pagination">
                      <button
                        disabled={offset === 0}
                        onClick={() => setOffset(Math.max(0, offset - 200))}
                      >
                        上一页
                      </button>
                      <span>
                        {offset + 1}–{Math.min(offset + 200, total)} / {total}
                      </span>
                      <button
                        disabled={offset + 200 >= total}
                        onClick={() => setOffset(offset + 200)}
                      >
                        下一页
                      </button>
                    </div>
                    {page === "review" && <Jobs jobs={jobs} />}
                  </>
                )}
                {page === "analysis" && <AnalysisPage />}
                {page === "system" && <SystemProfile data={profile} overview={overview} />}
                {page === "settings" && <SettingsPage jobs={jobs} />}
              </>
            )}
          </main>
          <footer className="statusbar">
            <span>
              <Database size={15} /> 数据源{" "}
              <i
                className={
                  "status-dot " + (overview?.sources.catalog?.ok ? "" : "off")
                }
              />
              {overview ? overview.sources.catalog?.ok ? "USGS 已连接" : "等待连接" : "状态待同步"}
              <span className="status-secondary">
                {" "}
                / {String(overview?.collector?.server || "公共 FDSN")}
              </span>
            </span>
            <span>
              <Signal size={15} /> 采集{" "}
              <i
                className={
                  "status-dot " +
                  (fresh(String(overview?.collector?.heartbeat || ""))
                    ? ""
                    : "off")
                }
              />
              {!overview ? "状态待同步" : fresh(String(overview.collector?.heartbeat || ""))
                ? "运行中"
                : "未运行"}
            </span>
            <span>
              <Activity size={15} /> 编目{" "}
              <i
                className={
                  "status-dot " +
                  (fresh(overview?.worker?.heartbeat) ? "" : "off")
                }
              />
              {!overview ? "状态待同步" : fresh(overview.worker?.heartbeat) ? "就绪" : "工作进程未启动"}
            </span>
            <span className="status-secondary">
              自动刷新 8 s · 所有时间 UTC
            </span>
          </footer>
        </div>
        {liveStation && (
          <LiveStation
            station={liveStation}
            onClose={() => setLiveStation(null)}
          />
        )}
        {modal === "review-login" && selected && (
          <Modal title="提交人工确认" onClose={() => setModal("")}>
            <ZhihuReview key={selected} eventId={selected} onConfirmed={() => {
              setModal("");
              setSelected(null);
              setPage("review");
              setNotice("目录事件已确认，确认依据已写入审计。");
              void reload();
            }} />
          </Modal>
        )}
        {admin && modal === "event" && (
          <EventForm onClose={() => setModal("")} onSaved={reload} />
        )}{" "}
        {admin && modal === "station" && (
          <StationForm onClose={() => setModal("")} onSaved={reload} />
        )}{" "}
        {admin && modal === "detect" && (
          <DetectionForm
            stations={stations}
            selected={selectedStations.slice(0, 32)}
            onClose={() => setModal("")}
            onSaved={() => {
              reload();
              setNotice("任务已提交，可在后台管理页查看进度。");
            }}
          />
        )}
      </div>
      {broadcast.mode === "tour" &&
        createPortal(
          <Suspense
            fallback={
              <div className="broadcast-stage is-immersive">
                <div className="broadcast-empty">正在准备地震演播…</div>
              </div>
            }
          >
            <BroadcastStage
              controller={broadcast}
              stations={stations}
              onDetail={onSelect}
              theme={theme}
              onToggleTheme={toggleTheme}
            />
          </Suspense>,
          document.body,
        )}
      {broadcast.notice && broadcast.mode !== "tour" && (
        <div className="broadcast-notice" role="status">
          <Activity size={22} />
          <div>
            <h4>收到新速报 · {broadcast.notice.source}</h4>
            <p>
              M {value(broadcast.notice.magnitude)} · {broadcast.notice.place}
            </p>
            <small>
              {time(broadcast.notice.origin_time)} UTC · 深度{" "}
              {value(broadcast.notice.depth_km)} km
              {broadcast.notice.status === "candidate" ? " · 候选未复核" : ""}
            </small>
            <button
              onClick={() => {
                broadcast.select(broadcast.notice!, broadcast.notice);
                broadcast.setMode("tour");
                broadcast.dismissNotice();
              }}
            >
              在地图上展示
            </button>
          </div>
          <button
            className="notice-close"
            aria-label="关闭速报提示"
            onClick={broadcast.dismissNotice}
          >
            <X size={14} />
          </button>
        </div>
      )}
    </AdminContext.Provider>
  );
}
