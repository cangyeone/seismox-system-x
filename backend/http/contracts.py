"""Human descriptions supplement generated request schemas without loading consumers."""

from copy import deepcopy
from ..routing import service_for
from .policy import access_for

# Keyed by handler, so multiple verbs still share the same domain contract.
DESCRIPTIONS = {
    "science_status":"管理员科学模块状态：候选/批准的模型及独立验证指标、有界共享波形缓存占用、待分发科学请求。不加载模型。",
    "science_job":"提交独立 quality/refine 任务。需要当前事件版本，202 返回任务 ID；精修仅限候选事件，不修改人工震相。结果在事件 science 字段和任务详情读取。",
    "label_event":"人工确认事件类型及依据；更新事件版本，标签与审计同事务。unknown/earthquake/blast/noise/landslide/other；旧版本409。分类不代表风险结论。",
    "science_datasets":"列出最多100个不可变训练集的ID、已复核事件数、人工震相数和分类事件数，不返回波形或存储引用。",
    "export_dataset":"异步导出最多200个已复核事件、2000个人工震相。完整三分量窗口保存为不可变对象，记录事件与震相版本；并发修改使导出失败。",
    "train_science":"独立离线训练任务：refinement CNN或classification波形特征softmax。按事件划分训练/验证，不自动启用模型。数据不足明确失败。",
    "approve_science_model":"显式批准达到独立验证门槛的候选模型，并记录审计。批准不代表启用；在 science 配置中选择模型ID后才进入新任务。",
    "pipeline_status": "管理员流水线状态：DB/queue/storage 后端及契约版本、采集文件保护数、本地/外部存储占用及归档状态、缺测补取台账摘要/最近20条未完成区间、最多100条活动科学任务租约；stream_cluster 包含计算节点、分片租约覆盖数、共享进度和关联重试摘要，不返回连接地址、凭证或本机路径。",
    "monitoring": "管理员告警面板：Prometheus pending/firing 规则、Alertmanager 活跃数和依赖状态；仅固定地址只读访问，不开放通用代理。",
    "health": "进程存活：status/time/version；公网网关另返回 module=display。不能代表数据新鲜度。",
    "readiness": "数据库可读：status=ready,time；失败为 503。外部数据源和模型不可用不阻止就绪。",
    "services_health": "管理员健康快照：status,services,shards,queues,scientific_jobs,disk_free_gb,disk_low；degraded 仍返回 200。",
    "diagnostics": "最近脱敏诊断：entries,scope,notice；最多 200 条，含 request_id、模块、HTTP 状态、耗时或守护恢复记录。轮转日志不替代科学修改审计。",
    "overview": "公开概览：platform_name,stations,enabled,online,events_24h,candidates,latency_s,sources,collector,worker,edge,time。",
    "dashboard": "显示网关持有的最近公开监测数据。overview、stations、events 各自刷新。updated_at 按字段记录最近成功时间，delayed 列出当前延迟或未加载的字段。",
    "system_profile": "公开算法与性能摘要，包含拾取窗口、关联、定位模式、走时介质与计算设备和最近测得的处理指标。配置写入仍需管理员。",
    "broadcast_feed": "实时演播列表：events,notices,cursor,sources；after 使用上次 cursor 增量读取通知；事件列表每次刷新。",
    "broadcast_brief": "GET 查缓存，POST 幂等准备解读。status 为 idle/queued/building/ready/deferred/unavailable；ready 含 analysis,geology,science,context,model,provider,total_budget。事件解读依据目录和 DeepSeek Web Search；地质或科普缺少匹配网页资料时对应文本为空。",
    "list_stations": "台站数组：id,network,station,location,channel,latitude,longitude,elevation_m,name,provider,enabled,last_sample,last_received,latency_s,status,error。状态 disabled/online/stale/waiting。",
    "add_station": "创建台站并审计，返回台站字段及 id/updated_at；id=网络.台站.位置。重复 409。",
    "edit_station": "全量提交 StationInput，虽为 PATCH 仍需必填字段。返回 id 和提交字段；不能修改标识，修改与审计同一事务。",
    "list_events": "分页目录：{items:[Event],total}，按 origin_time 降序；quality/event_type 支持质量与类型筛选，仅使用版本匹配的评估或人工类型；公开 provenance 仅保留科学来源。",
    "create_event": "人工录入历史事件，返回 Event；id 前缀 manual:，source/status=manual。请求超时后先查询核对，不能盲目重放。",
    "export_catalog": "返回 CSV 文件或 QuakeML XML，筛选条件与目录相同；QuakeML 深度单位米，JSON Event.depth_km 单位千米。",
    "event_detail": "Event 加 picks,stations,audit；stations 含 distance_km。匿名用户 audit=[]、无 picks.waveform_path；管理员可查看证据路径。",
    "edit_event": "全量 EventEdit + 当前 version + reason；成功返回 Event，version 加一并写审计；旧版本 409，刷新后人工合并。",
    "edge_status": "管理员推理状态：enabled,backend,picking（窗长/步长/重叠/采样模式/频率/批量/差分）,edge（采样点驱动窗口数、积压窗口数、已预热/预热/等待三分量台站、待固定候选、实际频率、内存、缺口丢弃、时间水位）,association（独立进程任务/错误）,npu,llm,benchmark,max_stations,interval_seconds,window_seconds,disk_free_gb,recent_picks。cluster 返回 multi_node,lease_seconds,domains（kind/partitions/owned_partitions/unassigned_partitions）,nodes（kind/node/live/lease_remaining_seconds/owned_partitions/report）,checkpoint_stations,oldest_fixed_time,association_retrying_groups,database_time；不返回租约令牌和私密地址。仅固定震相进入 recent_picks，run 记录实际 Hz/窗长/步长/分支/模式。",
    "stream": "SSE：每 5 秒 event: status，data 为 overview JSON。断线指数退避重连后重新拉取快照；不是持久事件总线。",
    "map_tile": "返回缓存的影像/地形瓦片二进制，kind 与范围见参数；保留 Content-Type/Cache-Control。不是 JSON。",
    "add_pick": "人工标注 P/S/Pg/Sg/Pn/Sn，返回 {id}；重复 409，台站不存在 422；更新事件版本、震相数和审计。",
    "edit_pick": "PickInput + 当前 version；返回 {id}，版本加一；旧版本 409，关联事件回到 candidate。",
    "remove_pick": "必须提供当前 version 与 reason 查询参数；返回 {deleted:pid}，删除和事件计数/版本/审计同事务。",
    "detect_job": "提交检测/关联任务，202 返回 {id,status:queued}；随后 GET /api/jobs。最多 32 站、1800 秒。",
    "relocate_job": "提交定位任务，202 返回 {id,status:queued}；算法、走时模型哈希、坐标模式、后验质量结果进入目录与证据；区域层状模型无法覆盖单个事件时记录原因并使用网格定位。",
    "job_detail": "读取指定持久任务的状态、进度、结果及失败原因；仅管理员可访问。",
    "magnitude_job": "提交独立震级任务，202 返回 {id,status:queued}；region 可覆盖后台 R11…R15，参数及事件版本在提交时固定。状态从 /api/jobs/{job_id} 读取。",
    "sync_job": "提交外部目录/台站同步任务，202 返回 {id,status:queued}。",
    "jobs": "最近 50 个任务数组：id,kind,payload,status,progress,result,error,created_at,updated_at。payload/result 为 JSON 字符串；状态 queued/running/completed/failed。",
    "configuration": "另含 location_models={engine,models}；config.location 支持独立经纬度/投影模型、投影参数和 Bayes Location 采样参数。后台配置：runtime（含 picking 连续批量滑窗/目标或原始采样率，storage 循环缓冲/外部归档策略）,runtime_schema,algorithms,llm,cloud_llm,seedlink,queue_capacity。picking 默认 10240 点窗口、1024 点步长、100 Hz 重采样、原始+差分批量；native 禁止重采样。外部归档不设期限；本地期限和容量至少启用一项。密钥不会返回。",
    "update_configuration": "保存 UpdateConfig，返回运行配置，修改写审计；storage 原子同步到本机缓存，维护进程下一轮生效；模型 provider 切换需显式配置，故障不自动转在线模型。",
    "login": "返回 authenticated,user_id,username,role,csrf,expires，设置 HttpOnly/SameSite=Strict Cookie；HTTPS 下 Secure。失败 401，同源拒绝 403，频繁失败 429。",
    "session": "返回 authenticated；已登录还含 user_id,username,role,csrf,expires。匿名访问不会自动创建管理员。",
    "setup_status": "公开返回 {initialized:bool}；不含初始化码或用户信息。已有用户时永久关闭首次初始化入口。",
    "setup": "提交 username,password,token，验证服务器签发的 30 分钟一次性初始化码，原子创建首位 owner。201 返回 ok,username,message；需重新登录。已有用户 409，无效码 403，频繁尝试 429。",
    "list_users": "仅 owner：返回 {items:[{id,username,role,enabled,version,created_at,updated_at}]}，不返回密码摘要或会话信息。",
    "create_user": "仅 owner：创建独立用户，201 返回用户公开字段。role 为 owner（账号管理员）或 admin（业务管理员，默认）；用户名忽略大小写唯一，冲突 409。",
    "update_user": "仅 owner：提交 version 与可选 role/enabled/password；修改只撤销目标用户会话，写入脱敏审计。至少保留一个启用 owner；并发冲突 409。返回用户公开字段。",
    "logout": "撤销当前会话并删除 Cookie，返回 {ok:true}。",
    "credentials": "校验 current_password，更新用户名/可选新密码并仅撤销该用户全部会话；返回 ok,message。不记录密码。",
    "broadcast_waves": "GET 查缓存，POST 幂等准备真实波形。status=idle/queued/pending/ready/deferred/unavailable，ready 包含 waves；无数据时明确不可用，不生成模拟波形。",
    "waveform": "返回真实波形显示包，见返回字典约定；points 400–6000，start/end 为带时区时间，窗口最多 1800 秒；不可用 502。",
    "analysis": "返回 statistics 与分析说明（详见开发手册）；use_llm=false 可公开统计，true 必须管理员；模型不可用 502，不篡改目录。",
    "catalog_report": "GET 读缓存、POST 幂等排队。ready 含五节智能解读 Markdown 报告、图表数据和模型信息。默认使用配置的 DeepSeek V4 Flash。days 仅 1/7/30/3650。",
    "relay_model": "兼容的服务端专用转发，需要 X-SeismicX-Relay；返回 payload,model,output_limit。输入 system+user 两条消息，总预算严格小于 7900；非公开自由代理。",
    "zhihu_session": "知乎人工确认的配置与会话状态，仅返回 available、authenticated。",
    "zhihu_start": "用待复核事件 ID 开始授权。仅接受本站同源请求，返回知乎授权地址及临时会话 Cookie。",
    "zhihu_callback": "知乎 HTTPS 回调，校验浏览器会话、时效和 state 后消费授权码。成功返回到待复核事件并设置独立复核 Cookie。",
    "zhihu_confirm": "通过知乎授权确认待复核事件。仅允许 candidate → reviewed，提交 version 和 reason，写入审计；无法编辑震级、震相或后台配置。",
    "zhihu_logout": "撤销当前浏览器的知乎复核会话。",
}


def enrich(raw):
    result = deepcopy(raw)
    result["info"]["description"] = (
        "SeismicX 模块接口契约。请求模型自动生成；动态返回结构见每个操作说明与 docs/API开发手册.md。"
    )
    result.setdefault("components", {})["securitySchemes"] = {
        "AdminSession": {"type": "apiKey", "in": "cookie", "name": "seismicx_admin"},
        "CSRF": {"type": "apiKey", "in": "header", "name": "X-CSRF-Token"},
        "ModelRelay": {"type": "apiKey", "in": "header", "name": "X-SeismicX-Relay"},
        "ZhihuReview": {"type": "apiKey", "in": "cookie", "name": "__Secure-seismicx-zhihu-review"},
    }
    for path, operations in result["paths"].items():
        for method, op in operations.items():
            handler = op["operationId"].split("_api_", 1)[0]
            op["description"] = DESCRIPTIONS[handler]
            access = access_for(path, method)
            op["x-module"] = "display" if path == "/api/dashboard" else service_for(path, method.upper())
            op["tags"] = [op["x-module"]]
            op["x-access"] = access
            op["security"] = (
                [{"ModelRelay": []}]
                if access == "relay"
                else [{"ZhihuReview": []}]
                if access == "zhihu-review"
                else [{"AdminSession": [], **({"CSRF": []} if method != "get" else {})}]
                if access in {"admin", "owner"}
                else []
            )
            op["x-retry"] = (
                "bounded-backoff" if method == "get" else "read-before-retry"
            )
            for code, explanation in {
                "401": "需要身份校验",
                "403": "权限不足或同源/CSRF 校验失败",
                "409": "版本或重复冲突；读取后人工合并",
                "429": "容量限制，遵守 Retry-After",
                "500": "内部异常，使用 X-Request-ID 排查",
                "503": "模块或存储暂不可用",
            }.items():
                op["responses"].setdefault(code, {"description": explanation})
            for response in op["responses"].values():
                response.setdefault("headers", {})["X-Request-ID"] = {
                    "description": "32 位十六进制请求追踪号；贯穿显示网关与业务模块",
                    "schema": {"type": "string"},
                }
    return result
