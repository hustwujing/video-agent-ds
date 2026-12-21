# 6. 配置、容量与资源预算

## 单一来源

- 所有数值控制项定义在 `shared/runtime_config.py`：名称、默认值、类型、最小值、最大值和英文说明必须同时存在。
- 中文含义维护在 `scripts/render_config_reference.py`，生成 `deploy/CONFIGURATION.md`；示例由 `python -m shared.runtime_config --example` 生成。
- 服务地址、模型名、凭证文件、Cookie 和入口路径等非数值配置记录在 `deploy/SERVICE_CONFIGURATION.md`。
- 新配置必须加入启动校验和测试；不得只在某个模块 `os.getenv(..., 魔法默认值)`。

生成输入归档使用 `GENERATION_INPUT_MAX_BYTES`（默认 65536，1024–262144）和
`GENERATION_INPUT_STORAGE_SECONDS`（默认 30，5–120）；同类 Media 配置相同，沿原
对象传输预算、已准入生成并发与 CLI 总期限执行，不按用户创建常驻进程。原请求列表
按单 job 与协议最多 100 个目标、三档路由有界读取（探测 301 行），恢复不能因调低新
目标配置而截断历史。workspace manifest 限额只保护清单，不能代替 Take／run_state
正文读取与生成前增长预算；原输入对象引用由独立原请求账本保留。累计正文边界未
验证时不得发布，单输入上限也不是十万用户同时到达的验收证据。

## 命名与单位

- 环境变量统一 `XIAOBAI_` 前缀，代码注册名不带前缀。
- 时间后缀明确 `_SECONDS` 或 `_MS`；字节使用 `_BYTES`；次数/数量使用 `_LIMIT/_COUNT/_RETRIES`。
- `CLUSTER_` 表示集群总预算；`*_WORKER_COUNT`/`*_INSTANCE_COUNT` 表示同类型部署数或进程总数，文档必须写清。
- 同名“并发”和“速率”不能混用：RPS 控制开始速度，concurrency 控制同时占用，queue limit 控制已受理积压。
- 0 是否表示禁用必须显式定义；禁止在不同模块解释成不同含义。

## 同配置和份额

- 同类型实例的配置文件必须完全相同，不能人工写本实例份额。
- 使用 `share/allocation` 将集群整数预算除以部署数并向下取整；余数保留，不按实例编号分配。
- 部署数增加不会自动增加集群总预算。扩容前先确定是增加副本还是提高业务容量。
- 本地份额可以为 0；服务必须安全保持 standby，而不是偷偷提升为 1。
- 随机 lease/node token 不是实例配置，不影响份额。

## 预算维度

Harness 的 stdout/stderr 由实际读线程在退出时关闭，不依赖 Popen 被 GC；启动中断
时只回收已经退出且无活跃读线程的原管道。共享实例的单会话取消不得关闭兄弟会话
的进程或管道。适配与重复启动验证见[内存生命周期](../../deploy/MEMORY_LIFECYCLE.md)。

每项功能至少评估以下资源中实际使用的部分：

- HTTP 请求速率、普通/控制预留并发、慢文件响应连接。
- API MySQL 连接总量和控制预留。
- SSE 集群、账号、对话和本地连接额度及握手速率。
- 对话/生成/剪辑队列数量、账号额度、最大等待时间。
- 导演集群并发、账号并发、Worker 数、Harness 数。
- 媒体 admission/poll 线程、沙箱全局容量、生成上游在途和 RPM。
- 请求体、附件、CLI 输出、事件日志、模型输入输出 token/字节。
- 本地/全机素材缓存、临时下载、解压膨胀、磁盘高低水位。
- Milvus 查询/写入批次、Indexer 租约和重建周期。

## 配置不变量

`runtime_config.validate()` 至少保持当前检查：

- 心跳间隔小于租约时长。
- API 控制预留小于总容量，普通请求至少有一个槽位。
- HTTP transport 预算覆盖普通 API 加 SSE。
- 数据库控制预留后仍有普通连接。
- SSE 集群额度覆盖 API 进程，浏览器退避覆盖服务器 Retry-After。
- 每个导演 Worker 至少可分配 Harness；素材 Indexer 租约长于单次远端操作。
- 缓存低水位小于高水位；默认页大小不超过最大页大小。
- 外层工具超时覆盖文档预处理和 VLM 最长时间。

新增相互依赖参数时必须增加类似启动失败校验，不能只写文档提醒。

## 容量制定

- 队列上限以稳定完成速率 × 可接受等待时间计算，再用混合负载压测校准。
- API 并发以到达速率 × 目标处理时间加控制预留估算；不能只看单请求平均 50ms。
- MySQL 预算按最坏并发 SQL 数、事务持续时间和服务副本计算，不直接等于 `max_connections`。
- 外部服务变慢时收紧对应新任务准入，查询、取消、回收和交付保留额度。
- 所有容量数字都必须能在日志或状态接口观察；无观测的限额无法验证。

## 十万用户并行使用的设计与验证门槛

**10 万用户同时到达、容量内分批准入并持续完成任务** 是系统长期容量目标，所有改动都必须保持朝该目标扩展的能力。它不是当前默认配置或已有十万条数据基准的承载认证，也不意味着绕过沙箱／供应商在途预算同时启动十万个重型任务。

容量评审必须声明以下负载模型，禁止只给一个“并发数”：

| 维度 | 必须记录的口径 |
| --- | --- |
| 用户与业务 | 同时使用／活跃用户数、账号／对话分布，消息、审批、查询、上传／下载、SSE、沙箱、生图、生视频的比例及峰值同时提交量 |
| 到达与持续 | 各类 QPS、突发倍率、并发连接／流、重连率、持续时间、历史／素材／任务规模、热点与冷缓存比例 |
| 执行与依赖 | 导演／模型／沙箱／供应商实际执行和在途量，依赖延迟、超时和故障，排队上限与最大等待时间 |
| 部署与资源 | 服务副本及相同配置，CPU／内存／磁盘／网络、DB／Redis／Milvus／BOSS／供应商预算、控制通道预留和增长估算 |
| 验收阈值 | 成功率、意外拒绝率、P95／P99、最长排队／恢复时间、稳定完成速率、连接／锁等待、资源水位和错误分类 |

- 允许十万到达用户按容量分批进入，不要求十万人同时执行任务。等待页面、草稿保留、已准入任务完成、资源回收与下一批准入都必须符合阈值；本轮主测观察约 3 个任务正常完成并清理、下一批等待用户进入执行即可收尾，不要求十万人全部完成或固定长时间观察。未进入用户仍完整记录等待状态；长期公平性另设专项验证。受控 429／503 与程序性异常分别统计，不能只统计已进入的少数人而隐藏其他用户。
- 压测至少覆盖多 API／Worker、真实混合业务、十万突发到达和分批持续运行、单热点账号／大量独立账号、缓存同时失效、依赖变慢／不可用、实例退出和恢复。不能只以单接口短测或空库计划外推整机／集群能力。
- 验证 DB 连接和锁竞争、Redis 命令数／内存／失效回源、通知扇出、SSE 轮换、磁盘与外部在途不会随用户数无界增长；大用户集合查询必须依索引、游标、固定批次及现有投影处理。
- 正常场景中的程序性异常、丢任务／数据、重复生成／扣费、越权串数据、额度／租约漂移、资源泄漏、饥饿与无故卡死必须为零。故障注入或无效输入导致的预期拒绝／失败必须可定位、可恢复或明确终态，不能作为不变量破坏的借口。
- 每次相关修改对照相同负载与资源的基线，记录吞吐、延迟、拒绝、锁／连接、内存／磁盘、回源量和恢复时间；未解释或未解决的容量退化不得合并发布。扩副本不替代优化热点权威行、全库扫描和调用放大。
- 报告分别列出设计目标、当前配置、数据规模基准、并发用户实测和未验证缺口。重型付费调用可使用具有真实时延／故障／回执语义的替身做入口压测，但必须标明替身，不能声称验证了供应商真实吞吐；真实付费验证另按授权和预算执行。

完整验收设计见[十万用户同时到达、分批准入与资源周转 Case](../../deploy/ARRIVAL_100K_CASE.md)，包含逐用户 Oracle、分层观测、持续时间、资源周转和失败判据。

## 配置加载与秘密

`shared/configure.sh` 的顺序是 MySQL 基础 → runtime → sandbox-agent → 服务专属 → storage，后加载覆盖前者。正式 `.env/*.env`、凭证和 token 只放 `.data/` 或权限受控文件，不提交 Git。

- 同类型服务不使用不同服务专属额度覆盖。
- 启动时执行数据盘、配置范围和必需凭证检查，失败即退出。
- 修改运行配置后重启受影响服务；修改入口配置后重新 render、`nginx -t`、reload。
- 前端配置由 API 下发，页面刷新后生效；不得在 JS 再维护另一份默认容量真相。

完整当前参数见 [配置参考](../../deploy/CONFIGURATION.md) 和 [容量设计](../../deploy/CAPACITY.md)。

统一 Media Worker 的图片、视频、编辑、素材发现各有独立调度器和线程预算；均按 MEDIA_WORKER_COUNT 向下均分。素材发现使用 CLUSTER_DISCOVERY_ADMISSION_SLOTS、CLUSTER_DISCOVERY_POLL_SLOTS 与 SQL 集群执行上限。默认 2 个统一实例，共 4 个新执行线程、2 个续办线程、4 个执行任务、20 个已受理任务；模型另限 4 个未决请求/每分钟 12 次，每任务至多 3 次请求。份额为零按既有 standby 规则处理；这些是默认预算，不是供应商吞吐承诺。

供应商生成在途默认上限为集群共 30 个，由 MySQL provider 准入锁统一保护；submitting／accepted／unknown 均占位，包括旧归档未决请求。每分钟提交速率、单任务生成并发及 Worker 线程预算独立，不随在途上限自动提高。恢复必须查询原 task_id；未知提交不重放。

提交使用独立 CLUSTER_SUBMIT_RATE_BURST，默认集群额外 8；每 API 桶容量为 1 + 总额外量 // API_INSTANCE_COUNT。补充速率仍为 CLUSTER_SUBMIT_RPS // API_INSTANCE_COUNT，空建会话仅走普通写入。复制会话、消息、确认、工作台操作和素材导入共用提交桶。默认双 API 每实例第六次立即突发受限，不拆分类别绕过总提交速率。增加 API 副本时余数保留，不能自动按每实例各加固定额外额度；若需每实例两次连发，必须显式配置足够总额外量。

普通写入使用独立 CLUSTER_WRITE_RATE_BURST，默认集群额外 32；双 API 各容纳 17 个令牌，覆盖 MAX_INPUT_FILES 默认 8 个附件的申请/完成 16 次请求。持续补充速度仍由 CLUSTER_WRITE_RPS 决定，不能提高速率或绕过普通并发、SQL 与控制预留；自定义附件批次数与实例数时重新核对总预算。登录/注册/SSE 握手继续使用 CLUSTER_API_RATE_BURST，查询/资源/控制保持原 CLUSTER_READ_RATE_BURST。

外部未决回收采用统一 Media Worker 的独立有界池：CLUSTER_EXTERNAL_RECONCILE_SLOTS 按 MEDIA_WORKER_COUNT 向下均分，每次只领 1 条原请求、网络墙钟有界。到期强制释放只减少本地占位，不证明上游任务终止；不得据此宣称远端绝对并发受本地名额约束。视频未确认默认 3600 秒，各资源独立配置，原请求禁止自动重发；详见[原请求对账](../../deploy/EXTERNAL_RECONCILIATION.md)。
导出任务新增独立 `CLUSTER_LIBRARY_EXPORT_SLOTS`、`LIBRARY_EXPORT_QUEUE_LIMIT`、`LIBRARY_EXPORT_MAX_BYTES`、`LIBRARY_EXPORT_TIMEOUT_SECONDS`、`LIBRARY_EXPORT_POLL_SECONDS`。执行线程按统一媒体部署数向下均分，余量保留；SQL 再限制有效集群份额。默认 2 个名额、32 个已受理任务、每任务原包 20 GiB、总墙钟 3600 秒、前台刷新 1 秒。每任务最多一个子进程、一个流式素材读取、一个上传，父子各最多一个瞬时 DB 连接（默认增加最多 4 个），内存／ZIP 目录按 LIBRARY_MAX_ITEMS 有界，暂存预算包含清单和 ZIP 元信息。新增配置必须随同类型全部服务一致部署。测试不把素材条数当作十万用户容量；测量及缺口见[导出容量证据](../../deploy/MATERIAL_EXPORTS.md#验证与容量边界)。

导出 SQL 批次由 LIBRARY_EXPORT_BATCH_SIZE（1–128，默认 64）与 LIBRARY_EXPORT_BATCH_PAUSE_MS（100–5000，默认 500）共同限制，均为服务端启动校验项；不能设零停顿或整库读取，所有媒体实例配置相同。默认两个执行槽合计至多约四个素材查询批次／秒，真实速率还受原包 I/O 限制；暂停时连接和事务均已释放。

模型网关连接/入口按 GATEWAY_ENTRY_LIMIT 除 GATEWAY_INSTANCE_COUNT 向下均分，SQL GATEWAY_INFLIGHT_LIMIT 为集群总量，含未知结果；同类实例相同配置。沙箱桥接固定每实例最多 4 个线程并具有总墙钟，不能以扩大进程数绕过。

BOSS 导出转存新增 CLUSTER_LIBRARY_EXPORT_UPLOAD_SLOTS（默认 2，按媒体部署数向下均分）、LIBRARY_EXPORT_UPLOAD_TIMEOUT_SECONDS（3600）、LIBRARY_EXPORT_UPLOAD_ATTEMPTS（5）、LIBRARY_EXPORT_UPLOAD_RETRY_SECONDS（30，指数退避至一小时）。SQL 独立限制上传／清理并发；每槽一个子进程、串行分片，默认至多约 128 MiB 分片缓冲，配置允许的 1 TiB 包时每片最多 112 MiB。已受理打包与未释放本地副本之和受原 QUEUE_LIMIT 限制；打包磁盘按源 ZIP、本机 S3 分片和最终对象三份峰值预留。详见[交付容量边界](../../deploy/MATERIAL_EXPORT_DELIVERY.md)。

导演模型新增 DSH_PROXY_ENTRY_LIMIT 的集群 Harness 向下均分入口和 DSH_MODEL_INFLIGHT_LIMIT 的 SQL 全局未决门；DSH_MODEL_UNKNOWN_RELEASE_SECONDS 必须大于 DSH_PROXY_TOTAL_SECONDS 加结算余量。归档不提前释放，进程退出也由原账本到期收敛。请求、响应、接收与绝对期限的边界见[导演模型生命周期](../../deploy/DIRECTOR_MODEL_LIFECYCLE.md)。
每个 Harness 的 HTTP 入口份额还必须覆盖其分配的原生会话并发；配置校验拒绝合法执行槽位被更小转发入口永久节流的组合。

准入对账新增 ADMISSION_AUDIT_* 七项统一配置；每个 Indexer 至多一个独立诊断线程、每线程一个短期 SQL 连接。默认两实例每 30 秒竞争一次，集群实际核查最多一份；每类成功后一天、失败 60 秒指数退避至一小时、类别间至少 5 秒，持久 schedule 与会话锁不按副本放大核查频率。默认 SQL SELECT 2 秒、结果租约 60 秒；实际启动间隔还受调度轮询影响。没有新增 Redis 操作、执行额度或外部请求。

状态刷新竞争采用 BROWSER_STATE_REFRESH_RETRY_MS（默认 1000，500–10000）与 BROWSER_STATE_REFRESH_RETRIES（默认 3，0–5，0 禁用短重试）。它们只限制浏览器只读协调重试，不能改变 SQL 单填充锁、API 读／SSE 准入、会话配额或业务任务重试。超限恢复 QUEUE_RETRY_SECONDS；所有同类 API 下发相同策略。容量评审见[刷新等待说明](../../deploy/ACTIVITY_REFRESH_WAIT.md)，有界竞争验证不能冒充十万用户验收。

账号分类准入 `QUEUE_OWNER_LIMIT` 默认及当前部署为 10，包含排队与运行；属于跨 API 的 SQL 账号总额度，不能乘以副本数。全局队列、执行租约和供应商在途分别限制。降低额度只阻止新的超额受理，保留已受理任务并等待释放；验证与恢复见[账号准入调整](../../deploy/ACCOUNT_ADMISSION_LIMIT.md)。

通知积压、事件正文和素材 descriptor 同时具有字节边界。SDK 通知采用有界匿名磁盘环形队列，超限显式失败且不阻塞共享 RPC reader 等待容量；事件和 descriptor 在读取正文之前按 SQL 长度预算分批。JSON 解码倍率、页缓存与同时活跃订阅数必须纳入容量计算，见[内存生命周期](../../deploy/MEMORY_LIFECYCLE.md)。

长稿页面读取额外使用 CLUSTER_SCRIPT_PAGE_TRANSFERS（默认4）按 API_INSTANCE_COUNT
向下均分的非阻塞本地名额；零份额及耗尽返回503/Retry-After，不能持连接排队。
每槽一个短命存储子进程，只读取最多512 KiB的准确范围；父进程退出回收子进程，
客户端断连仍由原存储墙钟（默认30秒）收敛。新分页包的 SCRIPT_PAGE_BYTES、
SCRIPT_PAGE_ROWS、SCRIPT_PAGE_COUNT_LIMIT、SCRIPT_PREVIEW_BYTES 默认分别为
512 KiB、64字段、128页、8 MiB；读取既存包保留固定协议上限，降配置不破坏历史。
SQL仍只保留64 KiB以内卡片，不将全文放进历史/SSE；每会话浏览器最多一页加目录，
编辑草稿仍计原聚合预算。资源对照须包含JSON展开、API线程、子进程和暂存，不把
页数或名额配置当成十万用户容量证明，见[分页契约](../../deploy/SOURCE_TODOS_SCRIPT_PAGES.md)。

方案正文、历史 Take 与私有执行副本统一经 shared/run_state.py。新生成先按整批预留并在预处理后复核，旧回执仅按原身份回收。读取在解析前限制到 32 MiB，容器起始标记与元素分隔符合计最多 524288 个，不计字符串内容。

## 生成历史增长预算

Media 的生成 CLI 在首个新请求前计算整批增长。每目标预留输入上限加 16 KiB，
每处绑定再预留 8 KiB，整批另留 16 KiB。独立限制 JSON 结构符号和转义序列，
每份 Take 输入最多 2048 个，每目标另留 1024 个，每处绑定 2 个，整批另留 4096 个。
新状态默认 8 MiB，历史读取和原请求回收硬限 32 MiB、524288 个标记。
实际编码仍须检查两类边界。配置下调不得截断原请求列表或放行新目标。

## 旧生成任务续查

GENERATION_LEGACY_POLL_TIMEOUT_SECONDS 仅约束旧工作区请求的继续排队，默认 960 秒，
范围 5 至 3600 秒，必须大于 GENERATION_POLL_SECONDS。按数据库首次处理时间计算，
各实例配置相同。生成 Worker 单次 task get 的进程超时复用 EXTERNAL_RECONCILE_REQUEST_SECONDS。
续查不增加线程池、队列、数据库表或每次轮询的工作区历史。

### 素材稠密向量预算

`LIBRARY_EMBEDDING_MAX_INPUTS` 是集群共用的累计授权上限，默认 0。历史占用不随模型或进程改变。
请求复用已有 API、DSH 检索名额及 Indexer 主租约，每个在执行的查询最多一次同步调用，
每个索引批次最多 64 个输入。向量维数和调用总期限由 `LIBRARY_EMBEDDING_DIMENSIONS` 和
`LIBRARY_EMBEDDING_TIMEOUT_SECONDS` 约束。端点、模型或维数变化必须新建基线并重新核对内存和
部署容量。无授权不得开启。

### 沙箱 SDK 连接池

SANDBOX_SDK_KEEPALIVE_SECONDS 范围 0～300，默认 3 秒，所有 Media Worker 使用同一值。启动器在 SDK 首次导入前导出，0 表示不保留空闲连接。该值按连接池生效，不按实例数切分。变更时核对 TLS 握手负载、观察池和超时，禁止同时放宽并发、请求预算或副作用重试。

XIAOBAI_TEMPLATE_ORIGINAL_ENABLED 默认 0。只在集中素材库中开启。按既有导演与 MCP 并发、
工具时限及单卡片对象字节上限执行，下载走现有会话附件限额。见[模板交付](../../deploy/TEMPLATE_ORIGINAL.md)。
