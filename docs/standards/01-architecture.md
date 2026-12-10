# 1. 架构与职责边界

## 当前实现锚点

| 组件 | 当前职责 | 主要入口 |
| --- | --- | --- |
| Nginx 与不可变前端 | 静态首页、登录页、Studio、素材馆；普通反向代理 | `deploy/nginx*.conf`、`scripts/publish_frontend.py` |
| API | 登录鉴权、请求准入、对话/附件/素材接口、历史与 SSE | `api/main.py`、`api/studio.py`、`api/materials.py` |
| 导演 Worker | 领取对话轮次、恢复 Harness 会话、调用工具、提交媒体任务 | `dsh-worker/main.py`、`shared/turns.py`、`shared/director_queue.py` |
| 生成/剪辑 Worker | 领取 `media_jobs`、调用上游生成或沙箱、核对并交付产物 | `edit-worker/main.py`、`shared/media.py`、`edit-worker/agent_job.py` |
| 模型网关 | 校验沙箱短期能力、预留/结算请求与 token 预算、转发模型流 | `model-gateway/main.py`、`shared/sandbox_authority.py` |
| 素材 Indexer | 从 MySQL 构建/切换 Milvus 派生索引，周期核对引用和索引 | `material-indexer/main.py`、`shared/material_indexer.py` |
| MySQL | 对话、任务、事件、租约、幂等、素材版本与投影的持久权威 | `shared/schema.sql`、`shared/material_schema.sql` |
| Redis | Worker/SSE 唤醒和可重建活动状态缓存 | `shared/*_ready.py`、`shared/live_state.py`、`shared/event_wakeup.py` |
| BOSS/S3 | 不可变上传、任务输入和交付文件 | `shared/objects.py` |
| Milvus | 可从 MySQL 重建的素材中文检索索引 | `shared/material_search.py` |
| 每进程 SQLite | 已下载素材包的本地 cache-state，不参与业务搜索 | `shared/material_cache.py` |

## 权威数据原则

1. MySQL 是任务是否受理、当前状态、执行身份、事件游标、素材版本和引用的最终判定来源。
2. Redis 丢失、淘汰或不可用不能丢任务；它只减少轮询延迟。不可用时按接口语义退避或走低频 MySQL 恢复，不得发明新的 Redis 权威队列。
3. Milvus 只保存派生搜索文档。索引损坏时从 MySQL 重建，不能反向覆盖素材元数据。
4. SQLite 只记录当前进程的本地包缓存。删除或损坏后可从 BOSS 和 MySQL 重建，不能影响 X/Y 版本语义。
5. 浏览器只保存草稿、展示缓存和游标。收到 202 之前草稿不能清除；服务器任务状态不能只存在浏览器。
6. BOSS 对象通过不可变引用、size 和 SHA-256 识别。数据库保存引用，不把大文件正文放入 MySQL JSON。

## 依赖方向

- API/Worker 可以调用 `shared/`；`shared/` 不得反向导入 API 路由或前端逻辑。
- 业务状态转换必须经领域函数完成，例如 `db.enqueue`、`turns.finish`、`media.finish`、素材引用 pin/release；路由不得复制半套状态更新。
- 外部 SDK 适配集中在 provider、objects、material_search、vision、aliyun 等边界模块；领域代码不散落供应商错误码和认证细节。
- 前端只能依赖公开 API、SSE 事件和下发配置，不读取服务器目录或推断内部表结构。
- 部署脚本只负责编排、迁移和验证，不成为在线业务路径。

## 代码组织与书写

- 运行版本为 Python 3.12；前端是无构建步骤的原生 JavaScript/CSS/HTML。未经架构评审不要引入第二套 Web 框架、ORM、任务队列或前端构建链。
- 文件和函数按领域命名：路由负责输入/权限/响应，`shared` 领域函数负责事务协议，供应商适配负责外部 SDK。不要建立含义模糊的 `utils.py` 大杂烩。
- 新函数保持单一职责；复杂状态转换拆成可命名、可测试的步骤。历史代码存在压缩式单行写法，它是现状而非新代码范式。
- Python 使用 4 空格、明确导入和参数化 SQL；跨模块数据结构、公共返回值和非显然参数应使用类型提示或清晰 schema。
- JavaScript 使用稳定业务 key 和小型纯函数处理状态；禁止把后端状态机复制成另一套只能在浏览器成立的规则。
- 注释解释不变量、锁顺序、故障机制和“为什么”，不重复代码表面动作。涉及 MySQL 赋值顺序、迟到 RPC 等非显然行为必须保留证据性注释。
- 功能改动不要夹带全仓格式化、改名或排序；需要机械重构时独立提交并证明行为未变。

## 变更要求

- 新服务必须声明：持久权威、派生状态、输入输出、幂等键、租约/并发模型、超时、恢复和部署拓扑。
- 跨组件传递必须使用稳定业务 ID 和版本/修订，不传递“某实例内存对象存在”这类隐式前提。
- 不允许把已有共享数据库事务拆成跨 HTTP 的分布式事务。需要跨系统一致性时使用本地事务记录意图和可对账执行身份。
- 不允许 API 请求同步等待长时间生成、剪辑、索引或大文件处理；受理后持久化任务并返回任务 ID。
- 同一能力只能有一个正式实现入口。实验代码位于 `experiments/` 时，在线调用必须由明确适配层引入，不能同时维护两套状态协议。

## 架构 Review 必答

- 数据写在哪，哪个系统是唯一权威？
- 进程在任意一步退出，另一个实例怎样接管？
- Redis、Milvus、BOSS 或模型服务不可用时，已受理任务会怎样？
- 用户刷新、跨 API 重连、跨 Worker 恢复时，使用什么游标或执行身份？
- 工作集达到队列上限、十万会话或十万素材时，内存、连接、磁盘和扫描量如何有界？

相关现有说明：[容量](../../deploy/CAPACITY.md)、[任务协议](../../deploy/TASK_PROTOCOL.md)、[素材 V2](../../deploy/MATERIAL_LIBRARY_V2.md)。
