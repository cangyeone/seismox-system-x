# 更新日志
## 3.8.0

- 同机 mmap 波形环形缓存，提交后发布、非阻塞读取、容量限制与归档回退。
- 独立震相精修、目录质量评估、人工事件分类和审计，过期任务拒绝提交。
- 已复核人工标注训练集、按事件划分的离线验证、候选模型批准与显式选择。
- 新增后台训练面板、事件质量面板、多机服务入口和完整 API 契约。
- JetStream 副本数契约，支持规划三节点部署并拒绝配置不一致。


## v2.0.0 - 2026-03-02

### 🚀 新增功能

#### 数据库集成
- ✅ 添加 SQLite 数据库支持 (Better-SQLite3)
- ✅ 实现地震数据持久化存储
- ✅ 实现台站数据自动同步和存储
- ✅ 创建数据访问对象 (DAO) 模式

#### 实时动画系统
- ✅ 新增地震事件爆炸动画效果
- ✅ 地图自动居中到新地震位置
- ✅ 多层涟漪扩散动画
- ✅ WebSocket 实时通知系统

#### WebSocket 增强
- ✅ 双向实时数据通信
- ✅ 客户端连接状态管理
- ✅ 自动重连机制
- ✅ 实时数据推送

#### API 扩展
- ✅ 新增 `/api/stats` 统计接口
- ✅ 增强地震数据查询能力
- ✅ 台站数据分类查询
- ✅ 健康检查接口增强

### 🛠 技术改进

#### 架构优化
- ✅ 分离关注点：数据库层、业务逻辑层、表示层
- ✅ 引入自定义 React Hooks
- ✅ 组件化动画系统
- ✅ 更好的错误处理和恢复机制

#### 性能提升
- ✅ 减少 API 调用频率（结合 WebSocket 实时推送）
- ✅ 数据库索引优化
- ✅ 内存使用优化
- ✅ 连接池管理

### 📁 文件变更

#### 新增文件
- `src/database/init.ts` - 数据库初始化
- `src/database/earthquakeDAO.ts` - 地震数据访问对象
- `src/database/stationDAO.ts` - 台站数据访问对象
- `src/hooks/useWebSocket.ts` - WebSocket Hook
- `src/components/AnimatedSeismicMap.tsx` - 带动画的地图组件
- `ecosystem.config.js` - PM2 部署配置
- `test.html` - 功能测试页面

#### 修改文件
- `server.ts` - 添加数据库集成和 WebSocket 增强
- `App.tsx` - 集成新功能和 WebSocket 连接
- `README.md` - 更新文档和功能说明

### 🐛 修复问题
- 修复端口冲突问题
- 优化模型加载失败时的降级处理
- 改进错误日志记录

### 🔧 配置变更
- 添加数据库依赖
- 配置 PM2 进程管理
- 优化环境变量支持

## 使用说明

### 启动应用
```bash
npm install  # 首次安装依赖
npm run dev  # 启动开发服务器
```

### 访问测试页面
打开 `http://localhost:3000/test.html` 进行功能测试

### 数据库文件
数据库文件位于项目根目录的 `seismic_data.db`

### 监控和维护
使用 PM2 进行生产环境部署：
```bash
pm2 start ecosystem.config.js
```

---
本次更新大幅提升了系统的实时性和数据持久化能力，为长期运行的地震监测服务奠定了坚实基础。
## 3.0.0

- PostgreSQL 正式目录、震相、配置、账户与审计；离线迁移逐行校验并保留源库。
- 独立采集 SQLite WAL 缓存与文件边界，PG/NATS 故障不阻断已订阅数据落盘。
- JetStream 三类事务消息、独立消费者、结果后确认、幂等重放及死信审计。
- Prometheus / Alertmanager 14 条告警与后台受保护面板。
- PostgreSQL 基础备份、WAL 归档、异机 restic 加密副本和隔离 PITR 演练。
- API 与消息协议、首次切换及后续 PostgreSQL 升级流程文档化。
