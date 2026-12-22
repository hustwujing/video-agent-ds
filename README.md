# Video Agent DS

当前版本记忆：用户于 2026-12-14 将当时已部署状态固定为 **V3**。版本基线、已验证能力、待观察事项和恢复边界见 [V3 版本记录](deploy/V3_BASELINE_20261214.md)，固定 Git 标签为 `v3`。后续开发不移动该标签。

## 开发与编码规范

本项目的工程契约入口是 [docs/CODING_STANDARDS.md](docs/CODING_STANDARDS.md)。规范不是通用模板，而是从当前 API、导演 Worker、媒体 Worker、MySQL/Redis/Milvus/BOSS、素材缓存、SSE、前端和部署脚本反向整理而成，并明确区分“当前已实现”“新代码必须遵守”和“现存技术债”。

所有升级、维护和修改以 **10 万用户同时到达、容量内分批准入并持续完成任务** 为容量目标：跨服务契约必须完整，消息、沙箱、生图、生视频等入口的准入与并发限制必须在实际执行路径生效，数据库和 Redis 必须遵守既有权威、租约、事务、缓存和资源边界。等待用户必须看到明确状态并保留草稿，已进入用户正常完成、清理资源后继续放行后续用户；不要求十万人同时执行。程序性异常、任务丢失、重复生成／扣费、跨用户串数据和无故停滞属于发布阻断。目标、当前配置与已验证承载量分别记录，不能将十万条数据基准写成十万并发用户已验证。详见[全局维护原则](docs/CODING_STANDARDS.md#全局维护原则与十万用户容量目标)及[容量与资源规范](docs/standards/06-configuration-capacity.md)。

提交前至少执行与改动相关的 [Code Review 清单](docs/checklists/code-review.md)；数据库结构、索引、事务、投影或迁移改动还要执行 [数据库变更清单](docs/checklists/database-change.md)；发布按 [部署清单](docs/checklists/deployment.md) 完成任务检查、配置备份、迁移、服务和线上验收。

本轮 10 万级最终结构、每项修改、配置含义、分布式不变量和实测结果汇总见 [最终改造报告](deploy/FINAL_100K_REMEDIATION.md)。

2026-12-12 的 181 条基线全量真机回归、逐次失败根因、修复提交、容量数据、付费任务与资源清理见 [全量真机报告](deploy/FULL_REAL_MACHINE_REPORT_20261212.md)。

真机验证使用 [185 Case manifest](tests/real_machine_cases.json)：原有 61 条、新增 124 条。其中 39 条标记为 `end_to_end_no_mock`：12 条真实付费／沙箱链路、10 条 V3 适配阶段、12 条真实 HTTP 用户行为、4 条 V3 分布式导演扩展和 1 条真实 Chromium→Nginx→API→DSH 主路径。它们覆盖普通问答、复杂建方案、冲突／反悔／快速连发、幂等、错误附件、BOSS 直传、VLM、Milvus、FFmpeg、Landlock、远程剪辑、专用工具优先、QC 会话接续、精确参考图验收、专用剪辑接续及 DSH 全实例重启恢复。manifest 显式区分无 Mock 端到端、真实依赖、故障注入、浏览器契约和隔离容量证据；Mock 通过不能替代发布验收。`scripts/run_real_machine_cases.py` 可按影响标签选择回归并输出逐 Case JSON；未授权项明确记为 skipped。发现程序错误或明显体验问题时暂停批次、修复并立即部署，再按影响面回归。详细规则见 [测试发布规范](docs/standards/12-testing-release.md)。

各服务和组件另有目录内 `AGENTS.md`，集中列在[补充约束索引](docs/CODING_STANDARDS.md#服务与组件补充约束)：API、导演、生成／剪辑、Indexer、模型网关，以及 shared、沙箱运行时、前端、脚本和部署。先读公共规范，再读改动目录的领域约束；生成与剪辑共用 `edit-worker/AGENTS.md`。开发约束与 `director.md`、Harness 安全策略等运行提示词分别维护。

队列过期项优先退队，不受账号运行额度／沙箱容量阻挡；工具准入拒绝明确标为 queue_busy／queue_owner_full。DIRECTOR_OWNER_CONCURRENCY 默认 2，允许同账号不同对话并行，同一对话仍串行且受集群总并发限制。生成回执按上游 task_id 去重，同一媒体任务恢复时复用已完成结果，不再制造重复版本或重复累计本地估算；credits_spent 是估算，不是账单。历史重复项可用 scripts/reconcile_generation_receipts.py 先预览，再带备份及 --apply 校正，文件不删除。

集中素材馆入口为 `library.html`：版本化元信息和精确引用存 MySQL，不可变素材包与预览存 BOSS，中文关键词由独立 Milvus 服务检索。测试和生产都部署两个配置完全相同的 `material-indexer`，通过 MySQL 租约选出一个 leader，另一个热备；每次变更构建随机唯一的候选 collection，通过校验后提交 SQL 发布指针，已发布 collection 不再修改。30 分钟一致性核对与周期重建均不依赖实例编号；alias 仅为辅助入口。API、导演、生成和剪辑进程各自只有按需包缓存与 `cache-state.sqlite`，不会复制 10 万素材原文件；Indexer 全量基准另使用一次性临时 SQLite 作为有界构建缓冲，发布或失败后立即删除，它不参与在线检索。每个任务视图自动固定 platform、shared_assets 和蓝图／小队依赖闭包，正式模式不回退旧模板目录。点开具体素材后才按游标查看各服务 revision 及精确包缓存状态。详见 [素材馆](deploy/MATERIAL_LIBRARY.md)、[10 万级方案](deploy/MATERIAL_LIBRARY_V2.md)和[运行链路审计](deploy/MATERIAL_LIBRARY_RUNTIME_AUDIT.md)。

拍摄规则已按 ai-tool `744439a9693f28f090b7d88bc9bbdfa88a6d4bc3` 直切 V3：蓝图只接受 `template.blueprint/v3`，运行态只接受 `video_agent.run_state/v2`，不保留未上线旧协议兼容分支；角色／小队仍使用源项目当前 `template.character/v2`。素材馆展示正交画面层、场景重构、角色模式和声音能力，迁移保留素材 ID、归属、时间、历史版本与 BOSS 原件。完整协议、备份、迁移、X/Y 语义与回退方式见 [拍摄规则 V3 直切](deploy/SHOOTING_V3_CUTOVER.md)。

登录用户可浏览、下载和上传新素材；修改／替换和软删除只能由原上传者执行，管理员也不能越权。系统迁入素材为只读；越权明确返回 403 和原上传者／只读原因，并保存在上传记录中。LIBRARY_DEFAULT_ADMIN 仅控制全部上传记录的查询能力，不绕过归属校验。删除保留记录、BOSS 文件和历史版本。

进度面向用户显示素材准备、逐镜检查、结果整理与保存阶段；生成展示实际已完成／仍在处理数量，耗时按步骤计时，同一步骤的重复通知不会重复落事件或重置计时。生成供应商仍有任务未终态时不会提前显示“保存交付”；纯进度刷新保留当前阅读位置。切回浏览器前台、窗口重新获得焦点或从页面缓存恢复时，立即刷新会话列表与当前对话历史，合并同时发生的刷新，再按任务状态连接 SSE。视频缩略图使用视频元素，避免将 MP4 当图片显示。

通用沙箱任务按实际模型请求和工具调用显示“助手响应／执行操作／读取内容／整理内容”、累计操作次数、最近三项耗时及最近活动时间，不假定任务在处理视频或音频，不编造百分比或业务步骤。任务卡顶部只显示一次当前状态，步骤列表只保留此前阶段；`agent_running` 与实时活动共用一条执行阶段。刷新使用持久化的完整活动快照恢复；重复、乱序和旧修订事件不重置当前操作。详细活动只对新下发的运行时生效，旧执行显示明确的“详细步骤暂未上报”，不能把没有新事件当作健康证明。代码、文件内容、私有路径、模型提示与推理不进入公开活动。模型尚未启动且确认无副作用的准备失败在同一任务内按配置有限重试；次数用尽后导演不能自行新建任务，须等待用户明确要求重试。

工作台卡片、素材栏、手记和大图预览按节点增量更新；同一地址的图片和视频保持连接，进度／文字更新不会重建封面或重置播放，详情展开状态也保留。任务卡图片请求失败会明确提示并提供手动重新加载，重试不会随进度刷新反复触发。

`.w/`、`.data/`、正式环境配置（`.env`、`.env.*`、`*.env`）、本地配置和凭证不提交；`*.env.example` 示例保留在版本管理中。

线上对象存储仅使用 BOSS。服务端固定访问 `http://shjd-boss.bilibili.co`，公网固定使用 `https://boss-shjd.biliapi.net`。工作区及运行产物在 `<PREFIX>/runtime/sha256/`，素材库保留原引用。浏览器[分片直传](deploy/ATTACHMENT_UPLOAD.md)，登录下载经同源 API 鉴权后以 307 直达 BOSS。

相邻的导演消息按连续发言展示，只在第一条显示头像和名称；后续消息与正文对齐并保留段落间距，用户插话后重新显示头像。此规则同时适用于实时消息和历史恢复。

任务卡不展示内部脚本的重试和报错历史。处理中正常展示进度，成功后展示结果，最终失败时只展示终态失败原因；原始过程保留在后台诊断事件中。

全链路重试以副作用状态为准：无副作用的参数错误可同轮有限改参，无副作用的已知网络抖动可有限重连；accepted/completed 只续办原任务，unknown 只对账，权限与用户确认缺失等待条件变化。相同参数禁止原样重放，所有次数均配置化。完整矩阵见[重试与副作用语义](deploy/RETRY_SEMANTICS.md)。

提交超限时浏览器保留内容、附件和 request_id，显示等待提示，按 Retry-After（至少 5 秒）加随机抖动直接重试原提交接口；隐藏页面或离线时暂停，取消等待后停止提交。重试不再查询 /api/admission；旧兼容接口仅返回 API 内存提示，不查询数据库或 Redis。收到 202 后才清除待提交记录。

API 自带统一的速率／并发准入，在登录查库前用本地内存完成，不依赖 Nginx 配置。提交、登录、注册和 SSE 建连分别按集群速率除以 API 进程数向下取整。默认不积攒突发；`CLUSTER_API_REQUEST_LIMIT=0` 时，总并发自动按 `ceil(CLUSTER_SUBMIT_RPS × API_TARGET_SECONDS) + CLUSTER_API_RESERVED_REQUESTS` 推导，再均分；正整数兼容原手工上限。默认 10 次/秒、2 秒处理目标、16 个预留额度，对应单 API 总并发 36、普通请求 20。完整参数见 [CAPACITY.md](deploy/CAPACITY.md)。

多个 API 共享 MySQL、Redis、Redis prefix 和认证配置，SSE 不要求粘性会话：B 提交后通过 Redis 广播唤醒持有连接的 A，重连落到 B 时按共享事件游标补历史；连接配额使用跨实例 MySQL 固定期限预留，不依赖 Redis 键的存活。两 API 实机验证见 `tests/check_multi_api.py`。

等待室、有界队列及集群容量配置见 [deploy/CAPACITY.md](deploy/CAPACITY.md)。同类型服务使用完全相同的配置，根据集群总量和部署数自动计算相同本地阈值。

全部数值控制项的含义、默认值、单位、合法范围和作用域见 [完整配置参考](deploy/CONFIGURATION.md)；服务地址、模型、凭证及配置加载顺序见 [服务配置](deploy/SERVICE_CONFIGURATION.md)。表中是代码默认值，线上环境文件可覆盖，修改后须重启相应服务；入口配置需重新生成并重载 Nginx。多机部署禁止共享配置、SQLite、缓存、锁、日志、工作区和前端目录，专项结论见 [无共享文件审计](deploy/NO_SHARED_FILES_AUDIT.md)。

排队、超载、错误提示和资源边界的逐项检查见 [过载审查](deploy/OVERLOAD_REVIEW.md)。本轮增加读／文件／控制请求限速、慢文件响应额度、API SQL 保留额度、正文及素材内存／磁盘预算；所有新增数值都在完整配置表中解释。项目运行数据、临时文件、缓存和轮转日志必须放在数据盘，启动默认检查，禁止回退到系统盘。

图片识别超时为 `XIAOBAI_VISION_TIMEOUT_SECONDS=600` 秒；外层导演工具／桥接使用 `XIAOBAI_DSH_TOOL_TIMEOUT_SECONDS=720` 秒，须覆盖图片预处理与识别的总时间。

首页、登录页、CSS 和 JavaScript 由 Nginx 直接读取不可变静态目录，不依赖 API 可用性，也不占 API 业务额度。前端修改后先用 `PYTHONPATH=. .venv/bin/python scripts/publish_frontend.py --output /绝对路径/新版本目录` 发布，再更新 `XIAOBAI_INGRESS_FRONTEND_ROOT`，重新生成并检查、重载 Nginx。发布步骤见 [服务配置](deploy/SERVICE_CONFIGURATION.md)，避免 API 部署期间页面只剩内嵌背景图。

## 消息优先级与概率调度

优先级判断只读 Redis，不查询数据库或触发回源：用户等级为高优 **OR** 当前会话任一任务／导演轮次标记仍有效即为高优，否则普通。用户等级与各任务标记分开保存，任务结束只清自身，其他任务不受影响；有效心跳／续办续期，异常由租约接管和 TTL 兜底。用户等级注册／更新提交后写缓存，后台定时按游标刷新；普通请求、缓存过期和 Redis 故障不会造成优先级 SQL 穿透。

消息正文仍只有 `turns` 一份，缓存判定的类别随入队事务持久化，重复请求不重新升级。后来的优先 B 不越过先前普通 A，只使会话成为优先候选，仍按 A→B 串行。Worker 只有本地轮次／Harness 有名额时才按 `DSH_PRIORITY_PICK_PERCENT`（默认 75%）先尝试高／普通类别，空类别立即尝试另一类；保留原集群／账号运行计数与租约，不实施 9／3 硬分额，不保证固定等待时间。

受控设置用户等级先预览：`PYTHONPATH=. .venv/bin/python scripts/set_user_priority.py --user-id <id> --priority 1`；明确应用时加 `--apply`。普通用户没有自助提级接口。该能力不改变鉴权、付费、沙箱及生图／生视频额度。实现与异常恢复细节见[消息优先级契约](deploy/PRIORITY_MESSAGE_DESIGN.md)。

## 导演 Worker、Harness 与对话并发

所有同类型服务配置必须相同，不配置实例编号。三项独立预算为：

| 配置（均加 XIAOBAI_） | 含义 | 当前部署 |
| --- | --- | ---: |
| DSH_WORKER_COUNT | 集群 Python 导演服务进程总数 | 3 |
| CLUSTER_DSH_HARNESS_COUNT | 集群原生 DS Harness 进程总数；每 Worker 向下均分 | 12 |
| CLUSTER_DIRECTOR_CONCURRENCY | 集群同时执行的导演轮次上限；本地并发也向下均分，MySQL 再统一检查 | 3 |

例如部署 3 个 Worker、全局 6 个 Harness、12 轮对话并发：每 Worker 管理 2 个 Harness，最多同时处理 4 轮不同对话。同一对话的轮次保持串行。余数不分配；增加服务副本数不会自动增加集群总预算。

Harness 常驻，不随一轮对话结束而退出。每轮从已提交检查点恢复到新工作目录；结束时释放该原生会话、等待日志落盘、保存检查点，再清理会话临时环境。单会话取消不关闭共享进程。监护线程检测原生进程退出后重新拉起；中断轮次会明确失败，不自动重放可能产生副作用的工具。下一轮从最后成功提交的检查点恢复。实现与固定 SDK 版本限制见 [会话生命周期](deploy/DSH_CONCURRENCY.md)。

## 一条消息如何处理

1. 浏览器先保留待提交内容和 request_id，再提交消息。普通入口转发到 API，在登录查库前统一检查速率和并发，并预留查状态、取消和下载通道。Nginx 的限流、连接限制和 503 拦截已回退。
2. API 校验登录、对话和附件归属；相同 request_id 和相同内容返回原任务编号。MySQL 事务检查账号额度、集群队列数量与最老等待时间，通过后持久化消息及 queued 事件，返回 202 和 turn_id。
3. 个人额度不足返回 429，系统容量不足返回 503，均带 Retry-After。未受理内容保留在浏览器；按 Retry-After（至少 5 秒）加随机抖动，直接用同一 request_id 重试受保护的提交接口。等待室尚无严格 FIFO 放行票据。
4. 排队中的已受理任务每 15–30 秒检查 Redis 活动状态，空闲会话每 60–120 秒检查；打开对话时用普通历史接口恢复记录，未运行时不建立 SSE。Redis 缓存失效时受分布式锁保护回查 MySQL，不可用时返回 503 退避。
5. 导演 Worker 被 Redis 唤醒或兜底领取任务。MySQL 租约保证同对话串行，账号间公平领取；集群并发预算、本地线程和 Harness 池共同决定何时开始执行。
6. Worker 恢复历史并在独立工具上下文中执行。事件先写 MySQL，再通过 Redis 通知唤醒 API。运行中的浏览器建立 SSE 接收推送；SSE 定时补查用于补漏，建连首批事件只读取一次。
7. 如需生成或剪辑，导演提交持久化媒体任务后结束本轮，释放导演额度。媒体任务另受生成／剪辑队列、账号执行并发、上游在途与速率、沙箱容量约束。当前同一对话最多挂一个排队或运行中的媒体任务，第二个独立任务会被拒绝；明确修改当前 Agent 沙箱任务可更新原任务。
8. 媒体产物和最终结果仍通过原任务回执核对、保存与交付。浏览器收齐终态游标后关闭 SSE，刷新可恢复。Harness 故障不会自动重放任务；已受理上游任务按已有编号继续核对和回收。

SSE 独立限制当前为集群 32 条、每账号 2 条、每对话 1 条，MySQL 固定期限预留跨 API 实例计数，无周期数据库续期，API 再按部署数均分本地长连接额度（Nginx 连接限制已回退）。入口还限制 SSE 握手速率，普通接口不占 SSE 名额。断开即释放，实例异常退出后按租约回收；配额投影只在准入时创建，关闭与过期回收按同一顺序锁定已有投影。Redis 不可用时拒绝新建 SSE。异常重连从 30 秒基准退避并抖动，正常轮换使用短延迟重新鉴权。参数、作用域和生效方式见 [SSE 配置说明](deploy/CAPACITY.md)及[完整配置参考](deploy/CONFIGURATION.md)。

Video Agent DS 是一个可自托管的视频创作工作台。用户在对话里提交创意、上传素材并确认生成方案。宿主机上的 DeepSeek Harness 负责沟通和调度，沙箱中的 DeepSeek、Claude Code 或 Codex 可以编写脚本、执行剪辑并交付文件。

## 架构

```mermaid
flowchart LR
    Browser[Studio 浏览器] --> API[FastAPI]
    API --> DB[(MySQL 任务与对话)]
    API --> Redis[(Redis 唤醒通知)]
    Redis --> Director[DeepSeek 导演 Worker]
    Director --> DB
    DB --> Generation[外部生成 Worker]
    DB --> Edit[剪辑 Worker]
    Edit --> Sandbox[阿里云沙箱]
    Sandbox --> Gateway[模型网关]
    Edit --> Storage[(对象存储)]
    Generation --> Storage
```

- **对话与进度**由 FastAPI 和 SSE 提供。MySQL 保存对话、任务、抢占租约和事件。Redis 在事务提交后唤醒空闲导演 Worker，数据库轮询提供恢复路径。
- **生成和剪辑**共用任务调度。Worker 查完一轮后释放租约，后续 Worker 可以依托同一个上游任务 ID 或沙箱执行 ID 接手。剪辑完成后校验并归档产物，再回收沙箱。
- **模型网关**为沙箱提供 DeepSeek、Claude Code 和 Codex 的流式模型接口。短期凭证绑定当前执行和调用预算。上线时可配置对应的 Harness 模板、模型和私网网关。

## 本地试跑

需要 Python 3.12 和 MySQL 8.0.29+（部署验证版本为 8.0.46，支持 `SKIP LOCKED` 和幂等创建触发器）。先创建专用数据库和应用账号；用具备 DDL/TRIGGER 管理权限的迁移账号导入两份 schema，应用使用业务读写账号。开启 binlog 且未信任函数创建者时，安装触发器还需服务器要求的管理权限；迁移会在 DDL 前检查，不能为此放宽全局安全设置。下面使用数据库名 `xiaobai_ds`，数据库端口 `3306`。

```bash
git clone https://github.com/hustwujing/video-agent-ds.git
cd video-agent-ds
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
mkdir -p .data
cp deploy/runtime.env.example .data/runtime.env
mysql -h 127.0.0.1 -P 3306 -u migration_admin -p xiaobai_ds < shared/schema.sql
mysql -h 127.0.0.1 -P 3306 -u migration_admin -p xiaobai_ds < shared/material_schema.sql
```

在 `.data/runtime.env` 增加数据库连接配置，把占位密码替换成数据库账号的密码。

```dotenv
XIAOBAI_DB_HOST=127.0.0.1
XIAOBAI_DB_PORT=3306
XIAOBAI_DB_NAME=xiaobai_ds
XIAOBAI_DB_USER=video_agent
XIAOBAI_DB_PASSWORD=replace_me
```

先在三个终端分别运行下列命令。模拟模型可以用来验证注册、消息入队、Worker 领取和前端接收回复。

```bash
# 终端一
.venv/bin/python tests/model_stub.py 9900

# 终端二
DEEPSEEK_BASE_URL=http://127.0.0.1:9900 DEEPSEEK_API_KEY=local-demo ./dsh-worker/start

# 终端三
./api/start
```

浏览器打开 `http://127.0.0.1:3458/`，注册账号后发一句「你好」。对话应收到「小白回复：收到」。

## 接入实际服务

| 能力 | 配置 |
| --- | --- |
| 宿主机导演模型 | 在 `.data/dsh-worker.env` 配置 `DEEPSEEK_BASE_URL`、`DEEPSEEK_API_KEY` 和 `XIAOBAI_DSH_MODEL` |
| Redis 唤醒 | 用 `XIAOBAI_REDIS_URL` 指向各服务共用的 Redis，用 `XIAOBAI_REDIS_PREFIX` 设置键前缀 |
| 对象存储 | 在 `.data/storage.env` 设置[六项 BOSS 配置](deploy/SERVICE_CONFIGURATION.md#对象存储和上传)，所有用到存储的实例保持一致 |
| 剪辑沙箱 | 配置 `VIDEO_AGENT_EDIT_SANDBOX_*`、`XIAOBAI_MEDIA_TEMPLATE_*` 和 `XIAOBAI_SANDBOX_HARNESSES`，启动 `edit-worker/start` |
| 沙箱模型网关 | 配置 `XIAOBAI_GATEWAY_BIND`、`XIAOBAI_GATEWAY_*_UPSTREAM`、对应的 `*_KEY` 和沙箱可访问的 `XIAOBAI_GATEWAY_LOCAL`，启动 `model-gateway/start` |
| 图片、视频与素材发现 | 由 `edit-worker/start` 启动 Media Worker。生成只用[直连目录与授权报价](deploy/providers/direct-cutover.md)，探测路线不可售。素材发现独立限流 |
| 图片识别 | 配置 `BILIBILI_LLM_GATEWAY_API_KEY`；可用 `XIAOBAI_VISION_HOST`、`XIAOBAI_VISION_MODEL` 指定网关和模型，超时由 `XIAOBAI_VISION_TIMEOUT_SECONDS` 控制 |

并发、轮询、租约、超时、预算和上传限制见 [deploy/runtime.env.example](deploy/runtime.env.example)。生产部署示例位于 [deploy/](deploy/)。沙箱和生成链路需要各自的服务凭证与资源模板。

公开仓库包含应用代码、模板引擎、通用配置和模拟模型。模板与角色可按 [模板目录说明](templates/README.md) 添加自有素材。生产素材、运行记录和实际凭证保存在部署环境中。

所有可浏览的资源列表都使用服务端稳定游标：会话、方案、文件、模板目录、预设、素材、上传／更新记录、素材文件、逐服务同步状态、Indexer 和版本引用均无页码／OFFSET 兼容分支。浏览器只把游标栈显示成“第几页”。消息先加载最近一页，更早消息按需查看；实时游标独立，不因翻旧记录倒退。浏览器限制消息窗口、方案缓存和保留完整数据的会话数。默认 LIST_PAGE_SIZE=24、LIST_MAX_PAGE_SIZE=100，配置说明与验证矩阵见 [分页说明](deploy/PAGINATION.md)。

线上 Redis 为托管集群，本项目不调整其部署、内存上限和淘汰策略。原生 Cluster 路由用 REDIS_CLUSTER_MODE=1，代理入口用 0。SSE 名额由本地份额和 SQL 固定预留保证，Redis 被淘汰或重启不会清空连接额度；应用事件通知和状态缓存仍使用 Redis。

首次进入遇到 503／429 或网络暂不可用时，显示与主页一致的深色点阵入场页：胶片卷盘缓慢转动、画面逐帧亮起、倒计时自动重试。动画不产生额外请求，也不假装显示排队进度；系统减少动态效果偏好会停用动画。用户可先记下灵感，便签保存在浏览器，进入后带入空白输入框，不自动提交。入口退避参数见 BROWSER_BOOTSTRAP_RETRY_*。

每轮用户对话到后续生图、生视频、剪辑和结果交付的日志／展示口径见 [全链路进度与耗时](deploy/WORKFLOW_OBSERVABILITY.md)。系统排队按 MySQL 入库到 Worker 领取计算；处理时长独立，用户确认等待不算系统排队。后台接续通过 root_turn_id 关联原始请求，下载日志按资产编号串联。VLM 默认 qwen3.8-flash，图片与视频均支持；异步视频验收默认真实调用视频理解，只有请求实际失败时才回退关键帧。逐张识别显示实际序号，完整清单已校验时显示总数。

首页按事件类型查询最新媒体结果；状态和历史鉴权只读取必要的对话字段，减少普通进度扫描和工作区 JSON 传输。实测、回归及调度／配额／素材回收的待讨论风险见 [数据库读取优化说明](deploy/READ_QUERY_REVIEW.md)。

导演 Worker 使用 `director_owner_queue → director_conversation_queue` 两级持久投影领取任务，不再聚合活动 turns。提交只锁当前账号投影，领取按 `(eligible,last_started,id)` 保持账号公平，再按账号内队首顺序串行同一对话；过期运行租约通过 `(state,is_deleted,lease_until,id)` 定位并恢复。隔离 MySQL 中 100100 个活动对话实测领取 P50 5.27 ms、P95 6.16 ms，16 路竞争严格受集群并发额度约束。

导演账号与集群占用由 `director_owner_queue` 和 `director_queue_usage` 原子计数，不再按活动租约做运行期聚合；心跳在同一事务续权威会话与调度投影，任一 token 不匹配即丢失租约。

媒体任务由服务端保存创建时的 owner_id。`media_owner_usage` 统一统计同账号跨生成／剪辑的运行占用，`media_owner_queue` 保存各类别队首，`media_resource_usage` 保存运行及 cleanup 沙箱占用；领取只检查固定数量候选。等待上游的 running 任务仍占账号名额，权威与投影租约由同一心跳事务续期。准入总量仍由任务触发器维护。

素材任务引用自包含 `conversation_id/ref_type/task_id/item_id/item_version/active`，父任务终态在原事务释放；清理目标版本只做带索引的 `EXISTS ... LIMIT 1`，不再 JOIN turns、media_jobs 或 approvals。`material_version_usage` 用于快速展示，Indexer 以持久游标和固定批次逐版本核对精确引用，整轮完成后才更新时间水位，不把全库引用装入内存。本机包清理还需获得 `.lease` 排他锁，不能删除运行任务正在读取的版本。

消息准入由 turns 保存服务端确定的账号归属，`queue_admission_usage` 通过插入／更新／删除触发器与原事务同步计数；等待年龄使用覆盖索引 MIN，不再扫描全部活动任务。低频对账发现漂移后关闭该分类准入，只允许离线修复。按同等业务量比较数据库 CPU、读写和锁等待的结果见 [消息准入压力验证](deploy/TURN_ADMISSION_PRESSURE.md)。

模型网关鉴权与预算预留、导演停止检查、会话子记录删除已改为单表读取／索引清理，共减少 7 处运行期连表。权限及取消状态由原生命周期事务维护；压力对比、索引写入成本和统一迁移步骤见 [本批连表削减](deploy/BATCH_QUERY_PRESSURE.md)。

导演和媒体 Worker 现在由 Redis 通知立即唤醒，MySQL 只按较低频率兜底；媒体进度直接使用任务上的根链路快照。历史页改为事件单表分页后，按本页 ID 批量补轮次和审批状态。空闲 SQL、压力对比、故障行为、配置和仍保留的连表见 [Worker 唤醒与剩余查询审查](deploy/WORKER_WAKE_QUERY_PRESSURE.md)。

媒体事件使用应用内相对地址，保证图片、视频和下载在 `/updream-video-agent-ds/` 子路径下访问；旧数据在部署时直接迁移，不保留未上线协议的兼容分支。原因、数据校验和浏览器回归见 [图片／视频子路径预览](deploy/MEDIA_SUBPATH.md)。

首页媒体结果游标随事件事务维护，列表和详情直接读取会话表，避免每次刷新聚合事件历史。完整历史／SSE 游标保留原有用途。读写压力对比、迁移和一致性验证见 [首页结果游标](deploy/HOMEPAGE_RESULT_CURSOR.md)。

当前运行路径已无跨业务表 JOIN，也不再用 `JSON_TABLE` 展开 workspace：独立的 `conversation_workspace_files` 投影按稳定游标浏览，权威 workspace 与投影在原事务同时更新。停写迁移中的关联回填和一致性核对不进入在线请求。完整逐语句索引、最坏行数、锁与分布式契约见 [最终 SQL 审查](deploy/db-audit/FINAL_SQL_REVIEW.csv)。


## 数据保护、迁移与回归

当前项目允许停服升级，不维护旧运行协议兼容分支；现有会话、消息、工作区、任务、素材历史版本和对象原件必须保留。所有数据库迁移先停全部写服务，持 `shared.maintenance.offline()` 本机锁、MySQL 集群维护屏障和迁移命名锁，创建带 SHA-256、逐表行数及业务字段摘要的完整备份。DDL 失败不能用事务 rollback 假装恢复；保留源表／归档和备份，恢复只先写入空隔离库。

本轮只保留 `scripts/migrate_final_protocol.py` 作为最终停写迁移入口，不维护旧协议迁移链。它在新数据库副本上增加结构化事件引用、根轮次、workspace／活动／媒体调度／SSE 配额投影、分批软删除和素材引用核对游标，安装 12 个准入与活动触发器，按原列顺序复核逐表行数与 SHA-256；回填显式保留原 `ctime/mtime`。失败时保留源数据库、目标数据库和完整备份，不自动删除。沙箱创建前持久化 allocation token，迟到回执和清理只属于原分配；未确认的原分配保留容量，不直接重提。

上传完成确认在事务外检查对象，提交时重新校验票据。导演 `asset_list` 使用 `after/limit`，返回 `assets/next_cursor`；复制附件每批 200 条，默认总上限 `CONVERSATION_COPY_MAX_ASSETS=10000`，超限不截断原数据。缓存下载通过跨进程预留控制峰值；登录过期凭证由后台每批最多 500 条清理。存储盘点始终只报告，不能授权删除对象。

发布操作、14 项风险处理、恢复步骤及代价见 [统一整改记录](deploy/DB_RISK_REMEDIATION.md)。最终逐条 SQL 证据见 [整改清单](deploy/db-audit/FINAL_SQL_REVIEW.csv)。核心验证入口：

- `python -m unittest discover -s tests -p 'test_*.py'`：普通单测。
- `tests/run_mysql_queue_checks.py`：导演、媒体、多 API 准入的独立 MySQL 回归。
- `tests/check_remaining_db_risks.py`：最终结构规范、从当前部署结构直接迁移、原列摘要保留、备份恢复、分批软删除、SSE 跨 API 配额和引用对账游标专项回归。
- `tests/check_distributed_faults.py`：两个独立进程／数据目录和真实 TCP 故障实验，只使用隔离 MySQL、环回对象存储／供应商替身和测试 Redis，不调用付费服务。
- `tests/benchmark_db_standardization.py`：10 万活动对话、媒体队列、事件和素材投影的隔离负载对照。
- `scripts/audit_db_projections.py`：部署后只读检查 head/count/token、素材引用和检索版本，不修复、不重放任务。

SQL 测试需要测试服务器的 `MYSQL_ROOT_PASSWORD`，只创建并删除自身的 `xiaobai_claim_check_*` 库；不得指向业务库执行破坏性测试。部署前后的服务、配置、备份、恢复演练与验收必须按 [部署清单](docs/checklists/deployment.md) 执行。

跨服务接力、Worker 重启、持久素材地址、沙箱输入、迟到供应商回执及 Redis/Harness 恢复的本轮审查见 [分布式交接审查](deploy/DISTRIBUTED_HANDOFF_REVIEW.md)。素材状态使用逻辑地址与精确版本，禁止保存进程缓存路径；迟到受理回执登记原请求账本，任务推进仍受当前租约约束。

2026-12-12 对 20 类服务交接、显式/触发器隐式锁序、错误回传和分布式契约的逐项复审见 [全链路交接与锁序报告](deploy/HANDOFF_CONTRACT_REVIEW_20261212.md)。SSE、媒体超时/取消、沙箱准备回排、对话删除和素材引用均有针对反向等待的真实 MySQL 并发回归；不使用死锁重试掩盖锁序问题。

实际 TCP 断链、进程强杀／暂停、旧节点目录删除、迟到 HTTP 回执和维护丢权验证见 [分布式故障实测](deploy/DISTRIBUTED_FAULT_VALIDATION.md)。`tests/check_distributed_faults.py` 使用独立进程与数据目录、真实 MySQL 和 loopback 测试服务，不调用付费云服务或修改业务任务。
