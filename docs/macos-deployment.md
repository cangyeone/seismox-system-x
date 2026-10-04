# Mac mini 部署记录

首次安装和标准运维命令以 [运行与部署说明](运行与部署说明.md) 为准；本文保留硬件与迁移验证记录。

当前架构：公共 SeedLink / FDSN → Mac mini 采集与 PNSN 拾取 → skill Python REAL / grid → SQLite 目录；目录和演播解读使用 Qwen3-4B-MLX-4bit。阿里云继续提供 HTTPS，FRP STCP 将请求转发到 Mac mini 的 5012。

## 环境与目录

已验证平台为 Apple M4、16 GB 统一内存、macOS ARM64、Python 3.12。应用和模型使用独立虚拟环境；不依赖原 BM1684X 设备。

```text
~/SeismicX/
  app/          本项目、dist/、external/seismicx-catalog/
  venv/         应用、ObsPy、PyTorch、Numba
  mlx-venv/     MLX LM 与 ModelScope
  models/Qwen3-4B-MLX-4bit/
  runtime/      SQLite、波形、台站游标、目录事件证据、地图缓存
  config/       私密 frpc.toml
  logs/         各服务日志
  backups/      一致性数据库备份和迁移验证记录
```

在 Mac 上创建环境，应用依赖安装 `requirements.txt`，模型依赖安装 `deploy/macos/requirements-mlx.txt`。前端在开发机 `npm ci && npm run build`，复制构建产物、源代码和固定版本的算法 skill。不要复制其他机器的虚拟环境或 NPU 动态库。

模型按用户指定的 [ModelScope 仓库](https://www.modelscope.cn/models/Qwen/Qwen3-4B-MLX-4bit) 下载：

```python
from modelscope import snapshot_download
snapshot_download(
    "Qwen/Qwen3-4B-MLX-4bit",
    local_dir="/Users/YOUR_USER/SeismicX/models/Qwen3-4B-MLX-4bit",
)
```

所有 `YOUR_USER` 和根目录应换成实际用户路径。MLX LM 的 Apple Silicon 推理用法见[官方说明](https://github.com/ml-explore/mlx-lm)。当前固定版本为 MLX 0.32.3、MLX LM 0.32.0、ModelScope 1.40.1；模型在本地加载，不需要把推理请求发送给 ModelScope。

## 配置

`app/.env` 权限设为 600。必要配置如下；其他采集保留时长、数据源、在线模型密钥等按既有部署保留：

```ini
SEISMICX_DATA_DIR=/Users/YOUR_USER/SeismicX/runtime
SEISMICX_SKILL_DIR=/Users/YOUR_USER/SeismicX/app/external/seismicx-catalog
SEISMICX_PLATFORM_NAME=SeismicX Mac mini
SEISMICX_INFERENCE_BACKEND=mps
SEISMICX_EDGE_ENABLED=true
SEISMICX_EDGE_MAX_STATIONS=256
SEISMICX_EDGE_WINDOW_SECONDS=300
SEISMICX_EDGE_INTERVAL_SECONDS=60
SEISMICX_EDGE_INPUT_DELAY_SECONDS=20
SEISMICX_SEEDLINK_SHARDS=8
SEISMICX_LLM_BASE_URL=http://127.0.0.1:8012/v1
SEISMICX_LLM_MODEL=Qwen3-4B-MLX-4bit
SEISMICX_LLM_CONTEXT_TOKENS=7900
SEISMICX_LLM_OUTPUT_TOKENS=768
SEISMICX_BROADCAST_RELAY_URL=
```

已有后台配置优先于环境默认值，迁移时必须同步更新数据库里的接口和模型名称。在线模型接口及密钥仍分别使用 `SEISMICX_CLOUD_LLM_*`，不提交 Git。

PNSN 使用原始未滤波三分量，保持 skill 的滑窗、归一化和后处理。`mps` 使用 Apple Metal FP32；如果硬件不支持 Metal，只有显式选择 `torch-cpu` 才使用 CPU，不把 CPU 推理标记为 GPU。BM1684X 原后端仍保留。

## 守护进程

登录 Mac 桌面的部署用户后运行：

```sh
python deploy/macos/install_launch_agents.py --root "$HOME/SeismicX"
```

脚本创建 `~/Library/LaunchAgents/org.seismicx.{display,api,review,waveforms,analysis,briefs,storage,worker,collector,edge,feeds,model,watchdog}.plist（可选 tunnel 单独安装）`，使用 `gui/<uid>` 用户域。服务异常退出后自动重启，并在该用户登录时启动。它不是无需登录即可运行的系统 LaunchDaemon；启用了 FileVault 的机器重启后仍需解锁并登录。

- `api`：网页 / API，0.0.0.0:5012。
- `collector`：8 路 SeedLink 采集。
- `edge`：连续窗口检测与关联任务提交。
- `worker`：关联、定位和人工提交任务。
- `feeds`：参考目录和台站清单同步，不随 API 重启。
- `display`：5012 网页和独立模块转发；api/review/waveforms/analysis 在回环 5013–5016。
- `briefs`：事件解读独立消费；waveforms 和 analysis 各自消费波形与报告队列。
- `storage`：容量维护；`watchdog`：检查工作进度，自动恢复卡死进程。
- 旧 enrichment 用户服务由安装器退役，避免同时消费同一队列。
- `model`：MLX LM，**仅监听 127.0.0.1:8012**，关闭 Qwen thinking，限制并发和提示缓存。
- `tunnel`：Homebrew `frpc`，专用 STCP 配置。

模型服务的工作目录是 `models/`，因此 `Qwen3-4B-MLX-4bit` 是现存的相对模型路径。SeismicX 发起本地 LLM 请求时与 PNSN 共用计算锁；原始 MLX 接口不对公网开放。科普输出若增加原资料没有的数字，采用来源文本，并在卡片中注明。

```sh
launchctl print "gui/$(id -u)/org.seismicx.api"
launchctl kickstart -k "gui/$(id -u)/org.seismicx.api"
tail -n 100 "$HOME/SeismicX/logs/edge.log"
tail -n 100 "$HOME/SeismicX/logs/model.log"
curl --fail http://127.0.0.1:5012/api/health
curl --fail http://127.0.0.1:8012/health
```

## 数据迁移与公网切换

1. 先建立新的 STCP proxy 和云端 visitor，使用独立名称、密钥和回环端口，原公网指向保持不变。
2. 预复制 `runs/`、`edge-runs/`、`waveforms/`、`map-tiles/`。运行中复制仅用于预热，不能作为最终一致性备份；不要在复制期间让目标采集器向相同文件追加。
3. 完成模型和界面验证后，停止源端、目标端所有数据库和波形写入服务。使用 SQLite backup API 保存最终数据库快照，再对上述文件夹做增量同步和校验。
4. 将快照复制到目标机，保留原快照。仅对**目标副本**执行：

```sh
python deploy/macos/migrate_database.py /Users/YOUR_USER/SeismicX/runtime/seismicx.sqlite3 \
  --source-root /data/seismicx --target-root /Users/YOUR_USER/SeismicX
```

脚本调整绝对文件路径和本地模型配置，保留台站、事件、震相、后台账号哈希和历史审计；撤销复制过来的登录会话。迁移时中断的运行任务标记为失败，可人工重试；待处理任务及输入必须一起迁移。原审计记录保持原文。

5. 对照两端目录计数，运行 `PRAGMA integrity_check`、`foreign_key_check`，核对所有震相引用的波形存在，所有归档文件长度不少于其已提交偏移。检查源端任务涉及的 `edge-runs` 输入也已复制。
6. 启动 Mac 服务，检查新 visitor 的健康接口，再修改云端 Nginx 的 upstream。先 `nginx -t`，成功后 reload；不改变公网 URL、TLS 证书、管理员账号。
7. 验证公网首页、真实采集、人工复核波形、目录助手、手机演播和模型身份，再停止旧端自动启动。保留旧数据库、配置和路由备份供回滚。

当前专用云端链路：HTTPS 5012 → Nginx → 127.0.0.1:15013 → `seismicx-mini-5012` → Mac mini 127.0.0.1:5012。旧开发板 visitor 为 15012，保留作回滚备用。私密配置与账号见本机访问说明，不写入仓库。

## 验证记录

- M4 上 8 × 3 × 10240 的 PNSN 稠密网络推理，中位约 6.65 ms / 批；与 CPU 的最大概率差 3.58e-7。这是内核基准，不等于整条采集流水线的容量。
- 10 个真实台站：CPU 与 Metal 均检出 25 个震相，全部匹配，到时差 0，置信度最大差约 1e-6；Metal 预处理加推理约 3.16 s。
- 固定 skill 的 Python REAL 关联与 grid 定位链通过。完整 skill smoke 含未安装的可选 GaMMA，当前生产链未使用该算法。
- Qwen3-4B MLX 完成真实短请求和目录 Markdown 报告；示例报告实际 761 tokens，预算 2835 tokens。
- 首次迁移时本地后端 67 项测试、前端 9 项逻辑测试及生产构建通过。桌面 / 手机渲染、登录、目录助手和演播另经浏览器验证。

## 模块解耦更新

API 只提交和读取后台资料任务；新增 feeds 与 enrichment 用户服务。队列去重、有界、持久化，模型不可用时保留目录和波形服务。新增 doctor、SQLite 快照脚本、可重复 Mac 安装入口和依赖锁。更新不涉及公网服务器配置，当前 Mac mini 的台站订阅、管理员、目录与模型配置保持原值。

2026-10-04 解耦版本验收：在 Mac mini 独立目录新建应用及 MLX 虚拟环境，按安装入口执行固定算法安装、前端构建和 doctor；仅复用已下载的 Qwen 模型文件。79 项后端测试、9 项前端逻辑测试通过。独立进程实验验证 API 重启保留排队任务、模型接口不可用时统计可用、消费者强制退出后恢复任务并通过新 MLX 环境生成 Markdown 报告、已完成报告跨 API 重启复用。正式实例更新后 doctor 全部通过，198 台订阅继续采集，公开就绪接口 200，匿名运维接口 401。


## 进程级故障隔离更新

当前启动清单以 [运行与部署说明](运行与部署说明.md) 为准。公网入口继续指向 Mac mini 5012，内部新增端口无需对外开放。采集分片各自续传和恢复；标注、波形、目录分析和显示不共用进程。升级脚本先验证依赖，再停掉选中的旧实例并启动新服务，不重置 .env 或后台参数。依然只在桌面用户登录后自启动。
