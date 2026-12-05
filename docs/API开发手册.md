# API 开发手册

本手册对应 3.7.0。完整 HTTP 操作见 [自动生成的接口索引](API接口索引.md)，请求 JSON Schema、参数范围与鉴权描述见 [OpenAPI 3.1 文件](openapi.json)。登录后台后可访问 `/api/admin/docs` 和 `/api/admin/openapi.json`。JSON 文件可导入支持 OpenAPI 的客户端；目前动态返回结构主要通过操作说明和本手册记录，尚未给每种返回体增加强制 `response_model`，不能把 `{}` 响应 schema 理解为只返回空对象。

## 入口与边界

网页、手机、外部程序统一访问显示网关 5012。当前公网入口使用 HTTPS；内部 5013–5016 只绑定回环地址，不能绕过网关直接对外暴露。

| 所属模块 | 内部端口 | HTTP 职责 | 背景计算归属 |
| --- | --- | --- | --- |
| api | 5013 | 目录、台站查询、概览、地图、演播通知、解读提交、管理员健康与文档 | 外部同步 feeds；解读 briefs |
| review | 5014 | 登录、配置、人工标注和科学任务提交 | worker 执行科学任务 |
| waveforms | 5015 | 原始波形读取、展示波形任务 | 本进程波形队列 |
| analysis | 5016 | 数值统计、固定目录报告、自定义模型分析 | 本进程报告队列，独立模型服务 |

路由归属由 `backend/routing.py` 决定，业务装配由 `backend/http/registry.py` 决定。API 契约不要求消费者与请求进程一起运行。MLX 8012 是服务端模型接口，不对公网提供。

## 鉴权、错误与重试

公开目录、真实波形、自动解读和固定报告无访问口令。后台配置、任务明细、健康诊断、修改操作需要管理员。`POST /api/analysis` 只有 `use_llm=false` 的数值分析可匿名；自定义模型请求需要登录。兼容接口 `/api/internal/llm` 使用单独的服务端密钥，不能将密钥放进前端。

登录返回 `csrf` 并设置 `seismicx_admin` Cookie，有效期 12 小时。后续已登录的 POST/PATCH/PUT/DELETE 请求必须同时携带 Cookie、`X-CSRF-Token` 和同源 Origin（客户端若省略 Origin，仍需 CSRF）。修改密码/用户名仅撤销该用户全部会话。不要在 URL、命令历史或日志中放密码；文档不包含任何真实凭据。

账号角色为 `owner`（账号管理员）或 `admin`（业务管理员）。`/api/auth/users` 及其子路径仅 `owner` 可访问；其他已有管理接口两个角色均可访问。登录和会话查询返回 `user_id,username,role,csrf,expires`；匿名会话仍只返回 `authenticated:false`。

| 接口 | 请求 / 返回 |
| --- | --- |
| GET `/api/auth/setup-status` | 公开返回 `{initialized:bool}`；不含用户名或初始化码 |
| POST `/api/auth/setup` | 公开提交 `{username,password,token}`，需服务器签发的 30 分钟一次性码；原子创建首位 owner，201 后自行登录；已有用户 409，无效/过期码 403 |
| GET `/api/auth/users` | owner 返回 `{items:[User]}` |
| POST `/api/auth/users` | owner 提交 `{username,password,role?}`；默认 admin，201 返回 User |
| PATCH `/api/auth/users/{id}` | owner 提交 `{version,role?,enabled?,password?}`；密码空字符串保持原值，返回 User；撤销目标会话，版本冲突或最后一位 owner 被停用/降权返回 409 |

**User**：`id,username,role,enabled,version,created_at,updated_at`。`enabled` 返回 0/1、更新提交布尔值；不返回密码摘要。用户名忽略大小写唯一。创建/修改用户与脱敏审计同事务；初始化/登录共用每来源 5 分钟 10 次尝试限制。首次创建不自动登录，不在 URL 传密码或初始化码。终端生成码、直接初始化及恢复命令见 [后台管理说明](administration.md)。

每次网关/模块请求响应带 `X-Request-ID`，为 32 位小写十六进制字符串；合规的客户端追踪号可透传，它不具有授权作用。出现问题时保留此值和时间，在后台 `/api/admin/diagnostics?limit=100` 或本机 `runtime/diagnostics/*.jsonl` 对照查询。

| HTTP | 客户端处理 |
| --- | --- |
| 200 / 202 | 202 只代表科学任务入队；200 的演播任务仍需检查 `status` |
| 401 / 403 | 登录失效、权限或同源/CSRF 错误，不循环重试登录 |
| 404 | 事件、台站、震相或瓦片不存在 |
| 409 | 版本或重复冲突，重新读取并人工合并，不覆盖远端新修改 |
| 422 | 参数无效；FastAPI 验证错误为 `detail` 数组，业务错误为 `detail` 字符串 |
| 408 / 413 | 上传超过 10 秒或 1 MiB，缩小/修正请求 |
| 429 | 并发、队列或登录频次达到限制；有 `Retry-After` 时遵循它 |
| 500 / 502 / 503 | 内部异常、外部波形/模型失败、模块/存储不可用；保留追踪号 |

GET 可指数退避重试并设总期限。人工录入、标注、修改和科学任务提交没有通用 `Idempotency-Key` 支持，网络超时后须先查询确认是否成功，不得自动重放。事件解读、演播波形、固定分析报告的 POST 按稳定缓存键去重，可轮询对应 GET；`deferred` 表示未获得队列容量。客户端通常每 2–5 秒轮询，页面不可见时降频。

网关并发上限：目录 64、SSE 24、复核 24、波形 8、分析 4；上传和完整响应流都占用名额。请求取消释放网关名额，但不保证已提交的后台任务被取消。HTTP 断开不等于科学任务撤销。

## 时间、坐标与数据对象

时间输入采用 ISO 8601，必须带 `Z` 或明确时区，服务端归一为 UTC。经纬度采用十进制度，深度/震中距为 km，拾取时间及残差为秒。JSON 中 `null` 表示未知；波形缺测段不能当作零值。

**Event**：`id,origin_time,latitude,longitude,depth_km,magnitude,magnitude_type,place,source,status,rms,n_picks,azimuth_gap,method,velocity_model,version,monitored,notes,provenance,updated_at`。`provenance` 是 JSON 字符串，非嵌套对象。`version` 用于乐观锁。状态为 `candidate/reviewed/rejected/external/manual`；外部目录不等于本系统自动检测，候选不等于已复核。

详情额外返回 `picks,stations,audit`。Pick 含 `id,event_id,station_id,phase,time,score,residual_s,method,version`；管理员还可查看 `waveform_path`。匿名详情的 `audit=[]`，provenance 去除私密路径。列表返回 `{items:[Event],total}`，默认 200、最多 1000 条，以 `offset` 分页；这是实时变化的数据集，不保证翻页期间快照一致。

**Station**：`id` 格式 `NET.STA.LOC`，空位置码仍保留最后的点，如 `IU.ANMO.`。状态由订阅和采样新鲜度派生为 `disabled/online/stale/waiting`。`last_sample` 是数据时间，`last_received` 是接收时间；两个时间不能互换。新建/修改参数详见 `StationInput`，PATCH 目前是全量提交。

**原始波形显示包**：

```json
{
  "station_id": "XX.TEST.", "source": "GEOFON",
  "traces": [{
    "id": "XX.TEST..BHZ", "start": "2026-10-04T00:00:00Z",
    "sample_rate": 100, "npts": 6000, "units": "counts", "sample_stride": 15,
    "points": [[0.0, -2.0, 3.0], [0.15, null, null]]
  }]
}
```

这是结构示例，不是实测数据。每个 point 为 `[相对 trace.start 秒数,块最小值,块最大值]`，用于保峰值绘图，不是完整采样或已标定速度。科学算法读取原始 miniSEED。演播 `waves` 是这些包加 `distance_km`，并带 `start/end/origin_time/fetched_at/errors/retry_at`；`pending` 表示等待震后记录，`unavailable` 表示当前不可用。包络不能替代原始证据。

**数值分析/模型报告**：`statistics` 含 `count,days,source,time_start,time_end,daily,magnitude_histogram,magnitude_types,reviewed,candidates,missing_magnitude,coverage_verified,caveats` 等；`mode=statistics|llm`，`text` 是 Markdown。LLM 结果另带 `model,provider,total_budget,input_token_upper_bound,max_output_tokens,usage,truncated`。固定报告 ready 结构是 `{status,generated_at,report:上述分析对象,retry_at}`，Markdown 位于 `report.text`。客户端需安全渲染 Markdown，禁止任意 HTML 执行。

**事件解读**：ready 时返回 `analysis,geology,science`，带 `context.sources` 来源、`science_generation`、模型和预算字段。事件解读结合目录与 DeepSeek Web Search，区域地质和科普以相应网页资料为依据，资料不足时对应文本为空。知识库由智能解读报告调用。

**科学任务**：提交返回 `{id,status:"queued"}`；`GET /api/jobs` 返回最近 50 个任务，状态 `queued/running/completed/failed`，`payload/result` 为 JSON 字符串。`completed` 后读取关联目录确认科学结果，不能单凭 worker 心跳认定任务完成。

**后台配置**：GET `/api/settings` 中 `runtime={revision,config,updated_at}`；PUT 提交 `{revision,config}`，旧 revision 返回 409。`runtime_schema` 与 OpenAPI 的 `RuntimeConfig` 描述所有震相、关联、定位和系统参数。科学任务保留提交时的配置快照，后续改参数不会偷偷改写运行中的任务。

**知乎人工确认**：`/api/review/zhihu/session` 查询复核会话，`POST /api/review/zhihu/start` 接收 `event_id` 并返回知乎授权地址。回调地址为公网 `/api/review/zhihu/auth/callback`，需在知乎开放平台登记同一个 HTTPS URL。反向代理关闭该回调的访问日志，服务端校验临时会话、有效期和 `state` 后才交换授权码。只保留限时的复核会话摘要，授权令牌随交换请求结束释放。

`POST /api/review/zhihu/events/{eid}/confirm` 接收当前 `version` 和 `reason`，将候选事件标记为已复核并写入审计。审计标识为知乎授权会话，系统不读取用户资料。此权限仅适用于候选事件的确认，后台使用独立账号体系。设置 `SEISMICX_BACKOFFICE_OWNER_ID` 可将后台锁定到现存账号管理员的稳定 ID。

地图瓦片 `kind=elevation|satellite|relief`，分别最高 z=12/8/12；x/y 在 `[0,2^z)`，二进制响应保留来源类型。CSV 导出含表头并处理公式注入；QuakeML 深度单位为米。

## 调用示例

无账号的公开查询：

```python
import httpx

with httpx.Client(base_url="http://127.0.0.1:5012", timeout=10) as client:
    response = client.get("/api/events", params={"limit": 20, "offset": 0})
    response.raise_for_status()
    events = response.json()["items"]
    task = client.post("/api/analysis/report", params={"days": 7, "source": "all"})
    task.raise_for_status()
    # 按 status 轮询 GET /api/analysis/report；不要忙轮询。
```

管理员调用（凭据交互输入，不写死）：

```python
from getpass import getpass
import httpx

origin = "http://127.0.0.1:5012"
with httpx.Client(base_url=origin, timeout=15, headers={"Origin": origin}) as client:
    login = client.post("/api/auth/login", json={
        "username": input("Username: "), "password": getpass()
    })
    login.raise_for_status()
    client.headers["X-CSRF-Token"] = login.json()["csrf"]
    health = client.get("/api/admin/health")
    health.raise_for_status()
    print(health.json()["status"])
    # 修改事件前 GET 详情，带其 version 与 reason 全量提交 EventEdit。
    client.post("/api/auth/logout").raise_for_status()
```

## 内部数据契约和持续开发

`presentation_tasks` 有 briefs/waves/reports 三个 lane；原子领取、token 和进程锁保证只有合法拥有者完成任务。执行语义为至少一次，中断最多恢复三次，不能假定外部模型只被调用一次。`jobs` 属于科学 worker，运行中断明确 failed 并保留证据。`waveform_files` 是本地记录索引，`archive_offsets` 和 SeedLink 游标一起约束可重放边界。不得直接修改表去模拟已完成状态。

进程健康端点 `/internal/health` 只在对应回环端口使用，检查请求/队列工作期限；公开 `/api/health` 仅网关存活，`/api/ready` 仅目录数据库可读。业务新鲜度还须检查台站延迟、采集分片和报告状态。

改接口时运行 `python scripts/export_api.py`，审核 `docs/openapi.json` 与索引 diff，再运行 `--check` 和测试。新增路由必须登记具体描述，否则导出失败。CI 会检查请求结构和文档漂移；修改字段含义、状态机或权限时同时更新本手册。共享策略只依赖纯路由/鉴权契约，不依赖任何后台消费者。

兼容变更优先增加可选字段；删除/改名/改变单位需要显式迁移和客户端过渡期。`release.json` 的 API/数据库兼容代数独立于应用版本。数据库或 Python 依赖变更必须另做迁移/环境回滚验收，不能为了通过升级检查直接修改代数。

## 3.0 监测与内部消息

新增 `GET /api/admin/monitoring`（api 模块、管理员会话）：返回 `prometheus_up`、`alertmanager_up`、`alerts`（Prometheus 待触发/已触发规则）、`active_count`、`notification=dashboard-only`、`time`。依赖异常以状态字段表达，不允许请求任意 URL。匿名返回 401。

PostgreSQL、采集存储、三类 JetStream 消息、事务提交与 ACK 顺序、死信重放和恢复点语义见 [基础设施与灾难恢复](基础设施与灾难恢复.md)。内部 metrics/NATS/PostgreSQL 端口只监听回环地址，不属于公网 API。HTTP 共 41 项操作；生成契约用 `python scripts/export_api.py`，CI 用 `--check` 检查一致性。

## 3.1 流水线与后端替换

新增管理员只读 `GET /api/admin/pipeline`，返回 `contracts/database/queue/storage/backfill/workers`，供诊断补取和分布式任务领取；字段不含连接口令。HTTP 操作总数为 42，完整模式由 OpenAPI 生成。

数据库、消息与对象存储的 Python Protocol、回执语义、消息分区键、工作租约和切换条件见 [1.8 万台扩展与接口契约](18000台站扩展与接口契约.md)。新增后端必须运行同一故障契约测试，不能仅通过“连接成功”验收。目录事务与 outbox/inbox 必须保持原子性；模型、I/O 和存储上传不能放进数据库长事务。

## 连续滑窗拾取（3.3）

后台配置新增 `picking` 分组，支持固定窗口、步长、批量、差分、目标采样率/原始采样模式。采样时钟、检查点、固定水位、独立关联进程和 `/api/edge/status` 增量字段详见 [连续滑窗与批量拾取](连续滑窗与批量拾取.md)。

## 3.5 实时计算集群

`GET /api/edge/status.cluster` 与 `GET /api/admin/pipeline.stream_cluster` 返回同一脱敏集群结构，字段见接口索引。`nodes.report` 包括 assigned_stations、active_stations、over_capacity、backlog_windows、error_stations、windows、cycle_seconds 等最近周期计数；不是累积计数。离线节点保留最近记录供诊断，不能把旧计数当成当前吞吐。分片租约和共享拾取进度的事务接口见 `backend/edge/leases.py`、`checkpoints.py`；关联时间片契约见 `association_plan.py`。部署前提与切换顺序见 [多机部署说明](多机拾取与关联部署.md)。

3.6 的定位模型注册信息由 `GET /api/settings` 返回，独立模型/投影/采样参数在 `config.location` 保存。自动编目和人工重定位共用不可变模型任务快照，模型文件通过共享对象引用分发。完整契约见[贝叶斯定位与走时模型](贝叶斯定位与走时模型.md)。

3.7 新增独立震级工作进程、定位后自动 ML、逐台质量结果与响应管理，见[震级计算与质量控制](震级计算与质量控制.md)。
