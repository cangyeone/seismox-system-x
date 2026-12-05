# HTTP 接口索引

由 `scripts/export_api.py` 生成，请勿手工修改。请求字段、类型和约束见 [OpenAPI](openapi.json)，鉴权、返回结构和调用例子见 [API开发手册](API开发手册.md)。

## GET `/api/admin/diagnostics`

模块 `api` · 权限 `admin` · 操作 `diagnostics_api_admin_diagnostics_get`

最近脱敏诊断：entries,scope,notice；最多 200 条，含 request_id、模块、HTTP 状态、耗时或守护恢复记录。轮转日志不替代科学修改审计。

- `limit`：query，可选，`{"type": "integer", "maximum": 200, "minimum": 1, "default": 100, "title": "Limit"}`

## GET `/api/admin/health`

模块 `api` · 权限 `admin` · 操作 `services_health_api_admin_health_get`

管理员健康快照：status,services,shards,queues,scientific_jobs,disk_free_gb,disk_low；degraded 仍返回 200。


## GET `/api/admin/monitoring`

模块 `api` · 权限 `admin` · 操作 `monitoring_api_admin_monitoring_get`

管理员告警面板：Prometheus pending/firing 规则、Alertmanager 活跃数和依赖状态；仅固定地址只读访问，不开放通用代理。


## GET `/api/admin/pipeline`

模块 `api` · 权限 `admin` · 操作 `pipeline_status_api_admin_pipeline_get`

管理员流水线状态：DB/queue/storage 后端及契约版本、采集文件保护数、本地/外部存储占用及归档状态、缺测补取台账摘要/最近20条未完成区间、最多100条活动科学任务租约；stream_cluster 包含计算节点、分片租约覆盖数、共享进度和关联重试摘要，不返回连接地址、凭证或本机路径。


## POST `/api/analysis`

模块 `analysis` · 权限 `conditional` · 操作 `analysis_api_analysis_post`

返回 statistics 与分析说明（详见开发手册）；use_llm=false 可公开统计，true 必须管理员；模型不可用 502，不篡改目录。

- JSON 请求体：`#/components/schemas/AnalysisInput`

## GET `/api/analysis/report`

模块 `analysis` · 权限 `public` · 操作 `catalog_report_api_analysis_report_get`

GET 读缓存、POST 幂等排队。ready 含五节智能解读 Markdown 报告、图表数据和模型信息。默认使用配置的 DeepSeek V4 Flash。days 仅 1/7/30/3650。

- `days`：query，可选，`{"type": "integer", "default": 7, "title": "Days"}`
- `source`：query，可选，`{"type": "string", "default": "all", "title": "Source"}`

## POST `/api/analysis/report`

模块 `analysis` · 权限 `public` · 操作 `catalog_report_api_analysis_report_post`

GET 读缓存、POST 幂等排队。ready 含五节智能解读 Markdown 报告、图表数据和模型信息。默认使用配置的 DeepSeek V4 Flash。days 仅 1/7/30/3650。

- `days`：query，可选，`{"type": "integer", "default": 7, "title": "Days"}`
- `source`：query，可选，`{"type": "string", "default": "all", "title": "Source"}`

## PUT `/api/auth/credentials`

模块 `review` · 权限 `admin` · 操作 `credentials_api_auth_credentials_put`

校验 current_password，更新用户名/可选新密码并仅撤销该用户全部会话；返回 ok,message。不记录密码。

- JSON 请求体：`#/components/schemas/Credentials`

## POST `/api/auth/login`

模块 `review` · 权限 `public` · 操作 `login_api_auth_login_post`

返回 authenticated,user_id,username,role,csrf,expires，设置 HttpOnly/SameSite=Strict Cookie；HTTPS 下 Secure。失败 401，同源拒绝 403，频繁失败 429。

- JSON 请求体：`#/components/schemas/Login`

## POST `/api/auth/logout`

模块 `review` · 权限 `admin` · 操作 `logout_api_auth_logout_post`

撤销当前会话并删除 Cookie，返回 {ok:true}。


## GET `/api/auth/session`

模块 `review` · 权限 `public` · 操作 `session_api_auth_session_get`

返回 authenticated；已登录还含 user_id,username,role,csrf,expires。匿名访问不会自动创建管理员。


## POST `/api/auth/setup`

模块 `review` · 权限 `public` · 操作 `setup_api_auth_setup_post`

提交 username,password,token，验证服务器签发的 30 分钟一次性初始化码，原子创建首位 owner。201 返回 ok,username,message；需重新登录。已有用户 409，无效码 403，频繁尝试 429。

- JSON 请求体：`#/components/schemas/Setup`

## GET `/api/auth/setup-status`

模块 `review` · 权限 `public` · 操作 `setup_status_api_auth_setup_status_get`

公开返回 {initialized:bool}；不含初始化码或用户信息。已有用户时永久关闭首次初始化入口。


## GET `/api/auth/users`

模块 `review` · 权限 `owner` · 操作 `list_users_api_auth_users_get`

仅 owner：返回 {items:[{id,username,role,enabled,version,created_at,updated_at}]}，不返回密码摘要或会话信息。


## POST `/api/auth/users`

模块 `review` · 权限 `owner` · 操作 `create_user_api_auth_users_post`

仅 owner：创建独立用户，201 返回用户公开字段。role 为 owner（账号管理员）或 admin（业务管理员，默认）；用户名忽略大小写唯一，冲突 409。

- JSON 请求体：`#/components/schemas/NewUser`

## PATCH `/api/auth/users/{user_id}`

模块 `review` · 权限 `owner` · 操作 `update_user_api_auth_users__user_id__patch`

仅 owner：提交 version 与可选 role/enabled/password；修改只撤销目标用户会话，写入脱敏审计。至少保留一个启用 owner；并发冲突 409。返回用户公开字段。

- `user_id`：path，必填，`{"type": "string", "title": "User Id"}`
- JSON 请求体：`#/components/schemas/UserUpdate`

## GET `/api/broadcast/events/{eid}/brief`

模块 `api` · 权限 `public` · 操作 `broadcast_brief_api_broadcast_events__eid__brief_get`

GET 查缓存，POST 幂等准备解读。status 为 idle/queued/building/ready/deferred/unavailable；ready 含 analysis,geology,science,context,model,provider,total_budget。事件解读依据目录和 DeepSeek Web Search；地质或科普缺少匹配网页资料时对应文本为空。

- `eid`：path，必填，`{"type": "string", "title": "Eid"}`

## POST `/api/broadcast/events/{eid}/brief`

模块 `api` · 权限 `public` · 操作 `broadcast_brief_api_broadcast_events__eid__brief_post`

GET 查缓存，POST 幂等准备解读。status 为 idle/queued/building/ready/deferred/unavailable；ready 含 analysis,geology,science,context,model,provider,total_budget。事件解读依据目录和 DeepSeek Web Search；地质或科普缺少匹配网页资料时对应文本为空。

- `eid`：path，必填，`{"type": "string", "title": "Eid"}`

## GET `/api/broadcast/events/{eid}/waves`

模块 `waveforms` · 权限 `public` · 操作 `broadcast_waves_api_broadcast_events__eid__waves_get`

GET 查缓存，POST 幂等准备真实波形。status=idle/queued/pending/ready/deferred/unavailable，ready 包含 waves；无数据时明确不可用，不生成模拟波形。

- `eid`：path，必填，`{"type": "string", "title": "Eid"}`

## POST `/api/broadcast/events/{eid}/waves`

模块 `waveforms` · 权限 `public` · 操作 `broadcast_waves_api_broadcast_events__eid__waves_post`

GET 查缓存，POST 幂等准备真实波形。status=idle/queued/pending/ready/deferred/unavailable，ready 包含 waves；无数据时明确不可用，不生成模拟波形。

- `eid`：path，必填，`{"type": "string", "title": "Eid"}`

## GET `/api/broadcast/feed`

模块 `api` · 权限 `public` · 操作 `broadcast_feed_api_broadcast_feed_get`

实时演播列表：events,notices,cursor,sources；after 使用上次 cursor 增量读取通知；事件列表每次刷新。

- `after`：query，可选，`{"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}], "title": "After"}`

## GET `/api/catalog/export`

模块 `api` · 权限 `public` · 操作 `export_catalog_api_catalog_export_get`

返回 CSV 文件或 QuakeML XML，筛选条件与目录相同；QuakeML 深度单位米，JSON Event.depth_km 单位千米。

- `format`：query，可选，`{"type": "string", "default": "csv", "title": "Format"}`
- `source`：query，可选，`{"type": "string", "default": "all", "title": "Source"}`
- `status`：query，可选，`{"type": "string", "default": "all", "title": "Status"}`
- `q`：query，可选，`{"type": "string", "default": "", "title": "Q"}`
- `monitored`：query，可选，`{"type": "boolean", "default": false, "title": "Monitored"}`
- `quality`：query，可选，`{"enum": ["all", "pass", "needs_review", "insufficient"], "type": "string", "default": "all", "title": "Quality"}`
- `event_type`：query，可选，`{"enum": ["all", "unknown", "earthquake", "blast", "noise", "landslide", "other"], "type": "string", "default": "all", "title": "Event Type"}`

## GET `/api/dashboard`

模块 `display` · 权限 `public` · 操作 `dashboard_api_dashboard_get`

显示网关持有的最近公开监测数据。overview、stations、events 各自刷新。updated_at 按字段记录最近成功时间，delayed 列出当前延迟或未加载的字段。


## GET `/api/edge/status`

模块 `api` · 权限 `admin` · 操作 `edge_status_api_edge_status_get`

管理员推理状态：enabled,backend,picking（窗长/步长/重叠/采样模式/频率/批量/差分）,edge（采样点驱动窗口数、积压窗口数、已预热/预热/等待三分量台站、待固定候选、实际频率、内存、缺口丢弃、时间水位）,association（独立进程任务/错误）,npu,llm,benchmark,max_stations,interval_seconds,window_seconds,disk_free_gb,recent_picks。cluster 返回 multi_node,lease_seconds,domains（kind/partitions/owned_partitions/unassigned_partitions）,nodes（kind/node/live/lease_remaining_seconds/owned_partitions/report）,checkpoint_stations,oldest_fixed_time,association_retrying_groups,database_time；不返回租约令牌和私密地址。仅固定震相进入 recent_picks，run 记录实际 Hz/窗长/步长/分支/模式。


## GET `/api/events`

模块 `api` · 权限 `public` · 操作 `list_events_api_events_get`

分页目录：{items:[Event],total}，按 origin_time 降序；quality/event_type 支持质量与类型筛选，仅使用版本匹配的评估或人工类型；公开 provenance 仅保留科学来源。

- `q`：query，可选，`{"type": "string", "default": "", "title": "Q"}`
- `source`：query，可选，`{"type": "string", "default": "all", "title": "Source"}`
- `status`：query，可选，`{"type": "string", "default": "all", "title": "Status"}`
- `limit`：query，可选，`{"type": "integer", "maximum": 1000, "minimum": 1, "default": 200, "title": "Limit"}`
- `offset`：query，可选，`{"type": "integer", "minimum": 0, "default": 0, "title": "Offset"}`
- `monitored`：query，可选，`{"type": "boolean", "default": false, "title": "Monitored"}`
- `quality`：query，可选，`{"enum": ["all", "pass", "needs_review", "insufficient"], "type": "string", "default": "all", "title": "Quality"}`
- `event_type`：query，可选，`{"enum": ["all", "unknown", "earthquake", "blast", "noise", "landslide", "other"], "type": "string", "default": "all", "title": "Event Type"}`

## POST `/api/events`

模块 `review` · 权限 `admin` · 操作 `create_event_api_events_post`

人工录入历史事件，返回 Event；id 前缀 manual:，source/status=manual。请求超时后先查询核对，不能盲目重放。

- JSON 请求体：`#/components/schemas/EventInput`

## GET `/api/events/{eid}`

模块 `api` · 权限 `public` · 操作 `event_detail_api_events__eid__get`

Event 加 picks,stations,audit；stations 含 distance_km。匿名用户 audit=[]、无 picks.waveform_path；管理员可查看证据路径。

- `eid`：path，必填，`{"type": "string", "title": "Eid"}`

## PATCH `/api/events/{eid}`

模块 `review` · 权限 `admin` · 操作 `edit_event_api_events__eid__patch`

全量 EventEdit + 当前 version + reason；成功返回 Event，version 加一并写审计；旧版本 409，刷新后人工合并。

- `eid`：path，必填，`{"type": "string", "title": "Eid"}`
- JSON 请求体：`#/components/schemas/EventEdit`

## POST `/api/events/{eid}/magnitude`

模块 `review` · 权限 `admin` · 操作 `magnitude_job_api_events__eid__magnitude_post`

提交独立震级任务，202 返回 {id,status:queued}；region 可覆盖后台 R11…R15，参数及事件版本在提交时固定。状态从 /api/jobs/{job_id} 读取。

- `eid`：path，必填，`{"type": "string", "title": "Eid"}`
- JSON 请求体：`#/components/schemas/MagnitudeInput`

## POST `/api/events/{eid}/picks`

模块 `review` · 权限 `admin` · 操作 `add_pick_api_events__eid__picks_post`

人工标注 P/S/Pg/Sg/Pn/Sn，返回 {id}；重复 409，台站不存在 422；更新事件版本、震相数和审计。

- `eid`：path，必填，`{"type": "string", "title": "Eid"}`
- JSON 请求体：`#/components/schemas/PickInput`

## POST `/api/events/{eid}/relocate`

模块 `review` · 权限 `admin` · 操作 `relocate_job_api_events__eid__relocate_post`

提交定位任务，202 返回 {id,status:queued}；算法、走时模型哈希、坐标模式、后验质量结果进入目录与证据；区域层状模型无法覆盖单个事件时记录原因并使用网格定位。

- `eid`：path，必填，`{"type": "string", "title": "Eid"}`
- JSON 请求体：`#/components/schemas/LocationInput`

## PUT `/api/events/{eid}/science/label`

模块 `review` · 权限 `admin` · 操作 `label_event_api_events__eid__science_label_put`

人工确认事件类型及依据；更新事件版本，标签与审计同事务。unknown/earthquake/blast/noise/landslide/other；旧版本409。分类不代表风险结论。

- `eid`：path，必填，`{"type": "string", "title": "Eid"}`
- JSON 请求体：`#/components/schemas/LabelInput`

## POST `/api/events/{eid}/science/{kind}`

模块 `review` · 权限 `admin` · 操作 `science_job_api_events__eid__science__kind__post`

提交独立 quality/refine 任务。需要当前事件版本，202 返回任务 ID；精修仅限候选事件，不修改人工震相。结果在事件 science 字段和任务详情读取。

- `eid`：path，必填，`{"type": "string", "title": "Eid"}`
- `kind`：path，必填，`{"enum": ["quality", "refine"], "type": "string", "title": "Kind"}`
- JSON 请求体：`#/components/schemas/VersionInput`

## GET `/api/health`

模块 `api` · 权限 `public` · 操作 `health_api_health_get`

进程存活：status/time/version；公网网关另返回 module=display。不能代表数据新鲜度。


## POST `/api/internal/llm`

模块 `analysis` · 权限 `relay` · 操作 `relay_model_api_internal_llm_post`

兼容的服务端专用转发，需要 X-SeismicX-Relay；返回 payload,model,output_limit。输入 system+user 两条消息，总预算严格小于 7900；非公开自由代理。

- JSON 请求体：`#/components/schemas/ModelRelayInput`

## GET `/api/jobs`

模块 `review` · 权限 `admin` · 操作 `jobs_api_jobs_get`

最近 50 个任务数组：id,kind,payload,status,progress,result,error,created_at,updated_at。payload/result 为 JSON 字符串；状态 queued/running/completed/failed。


## POST `/api/jobs/detect`

模块 `review` · 权限 `admin` · 操作 `detect_job_api_jobs_detect_post`

提交检测/关联任务，202 返回 {id,status:queued}；随后 GET /api/jobs。最多 32 站、1800 秒。

- JSON 请求体：`#/components/schemas/WindowInput`

## GET `/api/jobs/{job_id}`

模块 `review` · 权限 `admin` · 操作 `job_detail_api_jobs__job_id__get`

读取指定持久任务的状态、进度、结果及失败原因；仅管理员可访问。

- `job_id`：path，必填，`{"type": "string", "title": "Job Id"}`

## GET `/api/map/tiles/{kind}/{z}/{x}/{y}`

模块 `api` · 权限 `public` · 操作 `map_tile_api_map_tiles__kind___z___x___y__get`

返回缓存的影像/地形瓦片二进制，kind 与范围见参数；保留 Content-Type/Cache-Control。不是 JSON。

- `kind`：path，必填，`{"type": "string", "title": "Kind"}`
- `z`：path，必填，`{"type": "integer", "title": "Z"}`
- `x`：path，必填，`{"type": "integer", "title": "X"}`
- `y`：path，必填，`{"type": "integer", "title": "Y"}`

## GET `/api/overview`

模块 `api` · 权限 `public` · 操作 `overview_api_overview_get`

公开概览：platform_name,stations,enabled,online,events_24h,candidates,latency_s,sources,collector,worker,edge,time。


## DELETE `/api/picks/{pid}`

模块 `review` · 权限 `admin` · 操作 `remove_pick_api_picks__pid__delete`

必须提供当前 version 与 reason 查询参数；返回 {deleted:pid}，删除和事件计数/版本/审计同事务。

- `pid`：path，必填，`{"type": "string", "title": "Pid"}`
- `version`：query，必填，`{"type": "integer", "title": "Version"}`
- `reason`：query，必填，`{"type": "string", "minLength": 2, "maxLength": 500, "title": "Reason"}`

## PATCH `/api/picks/{pid}`

模块 `review` · 权限 `admin` · 操作 `edit_pick_api_picks__pid__patch`

PickInput + 当前 version；返回 {id}，版本加一；旧版本 409，关联事件回到 candidate。

- `pid`：path，必填，`{"type": "string", "title": "Pid"}`
- JSON 请求体：`#/components/schemas/PickInput`

## GET `/api/ready`

模块 `api` · 权限 `public` · 操作 `readiness_api_ready_get`

数据库可读：status=ready,time；失败为 503。外部数据源和模型不可用不阻止就绪。


## GET `/api/review/zhihu/auth/callback`

模块 `review` · 权限 `public` · 操作 `zhihu_callback_api_review_zhihu_auth_callback_get`

知乎 HTTPS 回调，校验浏览器会话、时效和 state 后消费授权码。成功返回到待复核事件并设置独立复核 Cookie。

- `authorization_code`：query，可选，`{"anyOf": [{"type": "string"}, {"type": "null"}], "title": "Authorization Code"}`
- `state`：query，可选，`{"anyOf": [{"type": "string"}, {"type": "null"}], "title": "State"}`

## POST `/api/review/zhihu/events/{eid}/confirm`

模块 `review` · 权限 `zhihu-review` · 操作 `zhihu_confirm_api_review_zhihu_events__eid__confirm_post`

通过知乎授权确认待复核事件。仅允许 candidate → reviewed，提交 version 和 reason，写入审计；无法编辑震级、震相或后台配置。

- `eid`：path，必填，`{"type": "string", "title": "Eid"}`
- JSON 请求体：`#/components/schemas/Confirmation`

## POST `/api/review/zhihu/logout`

模块 `review` · 权限 `public` · 操作 `zhihu_logout_api_review_zhihu_logout_post`

撤销当前浏览器的知乎复核会话。


## GET `/api/review/zhihu/session`

模块 `review` · 权限 `public` · 操作 `zhihu_session_api_review_zhihu_session_get`

知乎人工确认的配置与会话状态，仅返回 available、authenticated。


## POST `/api/review/zhihu/start`

模块 `review` · 权限 `public` · 操作 `zhihu_start_api_review_zhihu_start_post`

用待复核事件 ID 开始授权。仅接受本站同源请求，返回知乎授权地址及临时会话 Cookie。

- JSON 请求体：`#/components/schemas/StartReview`

## GET `/api/science`

模块 `review` · 权限 `admin` · 操作 `science_status_api_science_get`

管理员科学模块状态：候选/批准的模型及独立验证指标、有界共享波形缓存占用、待分发科学请求。不加载模型。


## GET `/api/science/datasets`

模块 `review` · 权限 `admin` · 操作 `science_datasets_api_science_datasets_get`

列出最多100个不可变训练集的ID、已复核事件数、人工震相数和分类事件数，不返回波形或存储引用。


## POST `/api/science/datasets`

模块 `review` · 权限 `admin` · 操作 `export_dataset_api_science_datasets_post`

异步导出最多200个已复核事件、2000个人工震相。完整三分量窗口保存为不可变对象，记录事件与震相版本；并发修改使导出失败。

- JSON 请求体：`#/components/schemas/DatasetInput`

## POST `/api/science/models/{mid}/approve`

模块 `review` · 权限 `admin` · 操作 `approve_science_model_api_science_models__mid__approve_post`

显式批准达到独立验证门槛的候选模型，并记录审计。批准不代表启用；在 science 配置中选择模型ID后才进入新任务。

- `mid`：path，必填，`{"type": "string", "title": "Mid"}`

## POST `/api/science/train`

模块 `review` · 权限 `admin` · 操作 `train_science_api_science_train_post`

独立离线训练任务：refinement CNN或classification波形特征softmax。按事件划分训练/验证，不自动启用模型。数据不足明确失败。

- JSON 请求体：`#/components/schemas/TrainInput`

## GET `/api/settings`

模块 `review` · 权限 `admin` · 操作 `configuration_api_settings_get`

另含 location_models={engine,models}；config.location 支持独立经纬度/投影模型、投影参数和 Bayes Location 采样参数。后台配置：runtime（含 picking 连续批量滑窗/目标或原始采样率，storage 循环缓冲/外部归档策略）,runtime_schema,algorithms,llm,cloud_llm,seedlink,queue_capacity。picking 默认 10240 点窗口、1024 点步长、100 Hz 重采样、原始+差分批量；native 禁止重采样。外部归档不设期限；本地期限和容量至少启用一项。密钥不会返回。


## PUT `/api/settings`

模块 `review` · 权限 `admin` · 操作 `update_configuration_api_settings_put`

保存 UpdateConfig，返回运行配置，修改写审计；storage 原子同步到本机缓存，维护进程下一轮生效；模型 provider 切换需显式配置，故障不自动转在线模型。

- JSON 请求体：`#/components/schemas/UpdateConfig`

## GET `/api/stations`

模块 `api` · 权限 `public` · 操作 `list_stations_api_stations_get`

台站数组：id,network,station,location,channel,latitude,longitude,elevation_m,name,provider,enabled,last_sample,last_received,latency_s,status,error。状态 disabled/online/stale/waiting。


## POST `/api/stations`

模块 `review` · 权限 `admin` · 操作 `add_station_api_stations_post`

创建台站并审计，返回台站字段及 id/updated_at；id=网络.台站.位置。重复 409。

- JSON 请求体：`#/components/schemas/StationInput`

## PATCH `/api/stations/{sid}`

模块 `review` · 权限 `admin` · 操作 `edit_station_api_stations__sid__patch`

全量提交 StationInput，虽为 PATCH 仍需必填字段。返回 id 和提交字段；不能修改标识，修改与审计同一事务。

- `sid`：path，必填，`{"type": "string", "title": "Sid"}`
- JSON 请求体：`#/components/schemas/StationInput`

## GET `/api/stream`

模块 `api` · 权限 `public` · 操作 `stream_api_stream_get`

SSE：每 5 秒 event: status，data 为 overview JSON。断线指数退避重连后重新拉取快照；不是持久事件总线。


## POST `/api/sync`

模块 `review` · 权限 `admin` · 操作 `sync_job_api_sync_post`

提交外部目录/台站同步任务，202 返回 {id,status:queued}。


## GET `/api/system/profile`

模块 `api` · 权限 `public` · 操作 `system_profile_api_system_profile_get`

公开算法与性能摘要，包含拾取窗口、关联、定位模式、走时介质与计算设备和最近测得的处理指标。配置写入仍需管理员。


## GET `/api/waveforms/{sid}`

模块 `waveforms` · 权限 `public` · 操作 `waveform_api_waveforms__sid__get`

返回真实波形显示包，见返回字典约定；points 400–6000，start/end 为带时区时间，窗口最多 1800 秒；不可用 502。

- `sid`：path，必填，`{"type": "string", "title": "Sid"}`
- `start`：query，必填，`{"type": "string", "title": "Start"}`
- `end`：query，必填，`{"type": "string", "title": "End"}`
- `points`：query，可选，`{"type": "integer", "maximum": 6000, "minimum": 400, "default": 1200, "title": "Points"}`
