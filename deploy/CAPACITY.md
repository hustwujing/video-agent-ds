# 等待室与集群容量配置

统一参数见 `deploy/runtime.env.example`，部署时由 `shared/configure.sh` 加载 `.data/runtime.env`。
全部 API、导演、生成和剪辑进程必须访问同一 MySQL、同一 Redis，并使用一致的集群总量配置。
任务队列、幂等和执行租约由 MySQL 保证；Redis 仅负责事件通知、状态缓存；SSE 使用 MySQL 固定期限预留。

详细压力场景、验证证据和仍存在的容量边界见 [过载审查](OVERLOAD_REVIEW.md)。

## API 自带的准入保护

API 在登录鉴权查库前，用同一个进程内模块检查速率和并发，不访问 MySQL 或 Redis，不依赖配置 Nginx。空建对话只计入 CLUSTER_WRITE_RPS。复制请求通过该写入门并解析出非空 copy_from 后，在鉴权查库前与消息、审批确认、素材库导入和工作台操作共用 CLUSTER_SUBMIT_RPS；登录、注册和 SSE 建连分别计数。普通查询、文件读取、取消／单任务状态和其他写入分别由 CLUSTER_READ_RPS、CLUSTER_RESOURCE_RPS、CLUSTER_CONTROL_RPS、CLUSTER_WRITE_RPS 控制；读类使用 CLUSTER_READ_RATE_BURST，提交使用 CLUSTER_SUBMIT_RATE_BURST，普通写类使用 CLUSTER_WRITE_RATE_BURST，登录/注册/SSE 握手使用 CLUSTER_API_RATE_BURST。各 API 按集群总速率除以 API_INSTANCE_COUNT 向下取整，份额为 0 的请求类别返回 503。所有同类型进程使用相同配置；负载不均时空闲进程额度不借给繁忙进程。

2026-12-20 发布时确认无在途业务，备份配置，核验兼容迁移与 Nginx，再同步更新全部 API。无需改表、改配置或重启执行器。验证提交耗尽时空建仍进鉴权，复制与发消息返回带 Retry-After 的提交限流错误，并确认没有新增任务。回滚时同步恢复两台 API 的旧代码，空建将再次消耗提交额度。不自动重放创建或复制请求。

CLUSTER_API_RATE_BURST 默认 0，表示每进程的登录、注册和 SSE 握手各只保留一个即时令牌；速率 10 时约每 100ms 放行一次，空闲不会积攒额外突发。正值是集群额外突发额度，先均分再加基础令牌。超限立即返回 503 和 Retry-After，不在 API 内等待，也不进入鉴权和数据库。

CLUSTER_API_REQUEST_LIMIT 默认 0，自动计算总并发为 ceil(CLUSTER_SUBMIT_RPS × API_TARGET_SECONDS) + CLUSTER_API_RESERVED_REQUESTS，再均分至各 API。默认值 10 × 2 + 16 = 36；普通请求最多 20 个，16 个名额预留给取消、查任务、事件和下载。正整数覆盖总并发，兼容旧的 64；API_TARGET_SECONDS 仅用于计算，不是强制中断事务的超时。并发统计到响应头产生为止，SSE 完整连接另用本地上限＋MySQL 固定期限预留限制；文件／运行方案完整响应由 CLUSTER_RESOURCE_CONNECTION_LIMIT 限制到响应结束。其中 CLUSTER_API_CONTROL_RESERVED 默认 4 个槽位只能由取消／单任务状态占用。API SQL 连接另限 CLUSTER_API_DB_CONNECTION_LIMIT，控制操作预留 CLUSTER_API_DB_CONTROL_RESERVED。

Nginx 限流、SSE 连接限制和过载拦截已回退，API 响应按原状态码直接转发；首页和静态文件保持独立托管。此后调整保护参数只需重启 API，无需配置 Nginx。旧的入口速率、IP 限制和突发参数仅兼容解析，不再生效。

客户端收到 429／503 后保留正文、附件和 request_id，显示等待提示；按 Retry-After 等待并增加 0–100% 随机抖动，最少等 5 秒，再直接重试原提交接口。页面隐藏或网络离线时暂停重试，取消等待后不再提交。客户端不再先查 /api/admission；该旧兼容接口也已改为纯内存提示，不查 MySQL／Redis。收到 202 才清除待提交记录，随后按任务编号查询状态。

## 入口物理连接与过载返回

Nginx 使用共享 zone 的上游连接池，启用每 Worker 仅 1 条空闲 keepalive 连接，避免十万到达时对每个拒绝请求新建 TCP 连接并耗尽临时端口。活跃连接预算由 API 实际总请求并发 + SSE 总连接 + 完整文件响应预算推导，再按 INGRESS_INSTANCE_COUNT 向下均分；份额为零的入口不代理 API，而返回可重试等待。它只保护物理连接，消息／队列／执行／供应商准入仍在 API 和 MySQL，不新增 Nginx 业务限速。

上游无可用连接或连接失败（502／504）转换为带 Retry-After 的 503 JSON 等待响应；静态首页与 CSS／JS 不经过上游池。多节点入口仍要求相同配置。必须核对 Nginx 总 Worker／FD／连接预算与十万突发负载的匹配，不能仅提高业务并发。本次实测拓扑、失败修复和 DB／Redis／CPU／内存结果见[终极十万压力测试](ARRIVAL_100K_CASE.md)。

## 多 API 的状态与 SSE

SSE 连接建立后持续由同一个 API 进程服务；独立 activity/history 请求及断线后的新连接可以落到其他 API，不要求粘性会话。所有 API、Worker 必须共享 MySQL、Redis URL、Redis prefix 及认证配置。B 提交事件并完成 MySQL 事务后，通过 Redis Pub/Sub 广播，A 的订阅收到通知并读取 MySQL，推送到 A 持有的 SSE。通知遗漏时由定时补查恢复；重连根据 after 或 Last-Event-ID 从共享 MySQL 补历史，前端按 seq 去重。

SSE 连接上限使用共享 MySQL 固定期限预留，Redis 缓存淘汰不改变额度。A 的连接尚未释放时，在 B 可以建立同对话第二条连接；第三条受账号／对话总上限拒绝；正常断开释放，进程崩溃后按租约到期回收。两 API 实机验证见 tests/check_multi_api.py：B 提交、A/B 两条连接均在 3 秒内收到推送（兜底间隔 30 秒），断开 A 后到 B 按游标恢复。

导演 Worker 同样不绑定对话：A 提交媒体任务并保存检查点后，B 可领取下一轮并恢复会话。媒体完成事务只更新结果、文件和完成事件，不写导演检查点；需接续时按 media:job_id 幂等入队。B 尚在运行则接续等待，下一 Worker 取得对话租约后恢复 B 最新检查点。DSH 提交的 agent_edit 默认 `continue_after=true`，成功或失败都回到原对话，由任意 Worker 恢复最新 checkpoint；只有任务结果卡已完整回答且无需验收或总结时才显式关闭。edit_script 仍按调用方声明决定是否接续。tests/check_turn_handoff.py 使用真实 MySQL 验证交接顺序、最新检查点、重复回执及成功接续策略。

## 集群总量和实例数

`API_INSTANCE_COUNT`、`INGRESS_INSTANCE_COUNT`、`DSH_WORKER_COUNT`、`MEDIA_WORKER_COUNT` 都是整个集群相应角色的**进程总数**，不是每台机器的副本数。
所有同类型服务必须使用完全相同的配置，包括总量、部署数及其他控制参数，不配置实例编号。
现有 `worker_scale.py` 只管理本机 systemd，不能将集群进程数直接用于多台机器的本机扩容。

API 另用 `API_DEPLOYMENT_COUNT` 表示监听服务部署单元数；每个单元内部启动
`API_INSTANCE_COUNT // API_DEPLOYMENT_COUNT` 个相同 Uvicorn Worker，共享该单元监听端口。
当前单机双 API 配置为总进程 2、部署数 1；未来两台机器各一进程时，两台都配置总进程 2、部署数 2。

本地阈值公式为 `总量 // 实例数`，余量暂不分配。
例如集群媒体领取线程为 8、生成服务为 3 个进程，每个都是 2；扩为 4 个进程后仍各为 2。
允许线程份额为 0，该实例继续处理允许的观察或清理工作，不领取新任务。
不使用向上取整后每个实例至少 1 的方式，避免副本越多越突破总量。

| 配置（均加 XIAOBAI_ 前缀） | 范围和生效位置 |
| --- | --- |
| QUEUE_DIALOGUE_LIMIT / QUEUE_GENERATION_LIMIT / QUEUE_EDITING_LIMIT | 集群已受理总数，包含运行中任务；MySQL 事务统一检查，不按 API 副本重复计算 |
| QUEUE_OWNER_LIMIT | 每账号每类任务额度，跨实例共享 |
| QUEUE_MAX_WAIT_SECONDS | 对话排队最长时间 |
| QUEUE_GENERATION_MAX_WAIT_SECONDS / QUEUE_EDITING_MAX_WAIT_SECONDS | 生成、剪辑排队最长时间 |
| QUEUE_RETRY_SECONDS | 过载 Retry-After；浏览器再加 0–100% 抖动 |
| CLUSTER_API_REQUEST_LIMIT / CLUSTER_API_RESERVED_REQUESTS | 总并发 0 为自动推导，正整数覆盖；均分至 API，后者预留给任务操作；不计响应后的流传输时间 |
| API_TARGET_SECONDS / CLUSTER_API_RATE_BURST / CLUSTER_SUBMIT_RATE_BURST / CLUSTER_WRITE_RATE_BURST | 请求处理秒数／登录注册SSE额外突发／提交额外突发／普通写额外突发；默认 2 秒／0／8／32 |
| CLUSTER_DIRECTOR_CONCURRENCY | MySQL 保证的集群运行对话数；每个 Python Worker 按总量除以部署数计算并发，再分配给本地原生 Harness 池 |
| CLUSTER_DSH_HARNESS_COUNT | 集群原生 Harness 总数；每 Worker 按总数除以 DSH_WORKER_COUNT 向下取整，内部自动分配会话，无实例编号 |
| CLUSTER_{IMAGE_GENERATION,GENERATION,EDITING,DISCOVERY}_{ADMISSION,POLL}_SLOTS | 四类新执行／续办线程分别按 MEDIA_WORKER_COUNT 向下均分；同类实例配置一致，余数不分配 |
| SANDBOX_CAPACITY | 集群沙箱上限，保留现有 MySQL 占用计数 |
| PROVIDER_INFLIGHT_LIMIT / PROVIDER_REQUESTS_PER_MINUTE | 集群上游在途总数、每分钟提交数；事务串行检查；未知受理意图保守占位 |
| CLUSTER_LOGIN_RPS / CLUSTER_REGISTER_RPS / CLUSTER_SUBMIT_RPS / CLUSTER_SSE_CONNECT_RPS | API 自带限速，按 API 进程数分摊 |
| CLUSTER_ENTRY_RPS / CLUSTER_INGRESS_BURST / INGRESS_IP_RPS / SSE_CONNECT_IP_RPS / INGRESS_INSTANCE_COUNT | 兼容旧入口配置，限流已回退，不再参与准入保护 |
| ADMISSION_CACHE_SECONDS | Nginx 轻量准入状态缓存时间 |
| EVENT_POLL_SECONDS / EVENT_HEARTBEAT_SECONDS / EVENT_RECONNECT_SECONDS | SSE 丢通知补查、心跳、重新认证的间隔 |
| BROWSER_ACTIVITY_POLL_MS | 会话列表刷新间隔；后台标签页停止刷新，前台加随机抖动 |

媒体线程仅使用四类独立集群预算；旧通用本地线程配置已移除，不保留兼容解析。
`/api/limits` 返回当前 API 的部署数、集群队列上限与本地参考份额。
共享队列采用全局上限；本地参考份额不额外限制共享队列，避免空闲实例浪费容量。

## SSE 独立限额

`CLUSTER_SSE_CONNECTION_LIMIT` 默认 32，是所有 API 实例共用、由 MySQL 固定期限预留保证的集群连接预算；Redis 只负责唤醒与可重建缓存，不保存连接额度权威。每个 API 进程还按 API_INSTANCE_COUNT 均分本地额度。Nginx 连接限制已回退。这组名额独立于短 API 请求的自动或手工并发额度，普通查询、取消和下载不占 SSE 名额。

`SSE_OWNER_CONNECTION_LIMIT=2`、`SSE_CONVERSATION_CONNECTION_LIMIT=2` 分别限制账号和对话的跨实例连接数。先验证身份及对话归属，再领取名额。个人／对话满返回 429，集群／本地满或状态服务不可用返回 503，均带 SSE_RETRY_SECONDS（默认 30 秒）控制的 Retry-After。

连接建立时按 MySQL 时间写入一次绝对到期预留，期限为 EVENT_RECONNECT_SECONDS + EVENT_HEARTBEAT_SECONDS + SSE_RESERVATION_GRACE_SECONDS，默认 75 秒；完整响应最多 70 秒，通常在 60 秒发送轮换通知。没有高频 SQL 续期或 Redis 配额写入。正常关闭、客户端断开和初始化失败各执行一次释放；API 异常退出后名额最多保留到固定到期。名额登记无法确认时返回 503，不超额放行。Redis 不可用会影响轻量状态与通知，但不会清空 SSE 配额。

API 通过 CLUSTER_SSE_CONNECT_RPS（默认集群 10 次/秒）保护 SSE 鉴权和初始查询，通过本地连接份额与 SQL 固定预留保护完整生命周期；SSE_CONNECT_IP_RPS 是不再生效的旧入口配置。SSE 建连速率与消息提交速率分别计数。

异常重连从 BROWSER_SSE_RETRY_MS（默认 30 秒）指数退避，基准最大 BROWSER_SSE_RETRY_MAX_MS（默认 120 秒），最后加 0–100% 抖动；原生 EventSource 自动重连会被关闭。正常到期轮换使用 BROWSER_SSE_RECONNECT_MS（默认 1 秒）短延迟重新验证登录。完整响应在 EVENT_RECONNECT_SECONDS 加 EVENT_HEARTBEAT_SECONDS 内结束，覆盖慢接收方阻塞发送的情况。

服务端首帧也发送 EventSource retry 指令，降低仍使用原生自动重连的旧页面重试频率；未运行的会话补完历史后发送一次保活和终态再结束，兼容旧页面的历史恢复流程。完整的新退避与正常轮换行为在刷新页面后生效。

连接名额与短请求额度、数据库连接数不是同一指标。默认值为保守起步值，整体吞吐仍需混合负载压测。变更入口参数后重新生成 Nginx 配置并重载，变更 API 参数后重启 API，浏览器参数刷新页面后生效。

## 升级与验证步骤

导演共享进程及会话生命周期见 `deploy/DSH_CONCURRENCY.md`。`DSH_SUPERVISOR_SECONDS`、`DSH_RESTART_MAX_SECONDS`、`DSH_SESSION_CLOSE_SECONDS` 分别控制存活检查、最大重启退避和单会话释放超时。

工作台先通过 `/history` 分页恢复历史，再通过 `/activity` 判断是否连接 SSE。空闲状态每 60–120 秒检查，排队状态每 15–30 秒检查，均由 `BROWSER_IDLE_POLL_MS`、`BROWSER_QUEUE_POLL_MS` 配置。切到后台或关闭工作台时关闭 SSE；运行状态接收 SSE，读到终态游标后关闭。其他设备启动或完成的任务在下一次检查时恢复。

`/activity` 的会话状态和登录校验均优先读取 Redis。状态缓存由提交事务的事件失效，最长 `LIVE_CACHE_SECONDS` 秒；冷缓存由 Redis 分布式锁保护回查 MySQL，读取期间提交的新事件会阻止旧快照写回。登录缓存最长 `LIVE_AUTH_CACHE_SECONDS` 秒且不超过登录有效期，正常退出会写入撤销标记；数据库外部直接撤销会话最长存在该缓存时间的延迟。Redis 不可用时轻量状态接口返回 503，浏览器退避重试，不逐连接回查 MySQL；普通历史及任务操作仍按既有鉴权读取。SSE 首批事件复用建连时已读取的结果，不再重复查询。

1. 为同类型服务发布完全相同的总量及部署数配置。API 单元按 `API_INSTANCE_COUNT // API_DEPLOYMENT_COUNT` 启动本地 Worker，余数不分配。
2. API 保护随服务代码和统一配置发布；普通反向代理无需新增限流规则。`render_ingress.py` 只生成本站静态托管、转发和等待提示。
3. 执行 `nginx -t`，协调更新部署数并重启服务、重载入口。本地阈值依赖真实部署数准确，MySQL 的任务及上游硬上限独立兜底。
4. 用 `tests/test_capacity_config.py` 验证分摊，用 `tests/check_admission.py` 验证真实 Redis/MySQL。测试不调用付费生成服务。

默认值是保守启动值，不代表已验证十万人承载量。需要在独立环境逐级压测，观察数据库连接数、API P95、队列最老年龄、每分钟完成数后再调整。
当前等待室采用带抖动的竞争重试；已受理对话按账号最近调度时间公平领取，同一对话保持顺序。等待浏览器尚未持有严格 FIFO 放行票据。
状态缓存仅提供提示，实际提交仍在事务内重新检查容量；Redis 故障时 SSE 按配置补查 MySQL。
入口缓存和等待页默认位于项目同级的数据盘 `updream-video-ds-public` 目录；可统一设置 `XIAOBAI_INGRESS_CACHE_ROOT`、`XIAOBAI_INGRESS_WAITING_ROOT` 后重新生成配置，将它们放在有可用空间的数据盘。缓存目录须允许 Nginx 用户写入，静态页目录须允许读取；缓存临时文件同盘写入。
部署记录位于本机 `.data/releases/`，不提交运行配置或凭证。

## SSE 对数据库的增量

32 条连接按 60 秒轮换，稳定状态约每秒 0.53 次新建；登记和释放各一个事务，约 1.1 次事务／秒。该数字只描述名额管理，不包含鉴权、首批历史、Redis 通知唤醒后的事件读取及 30 秒兜底补查。SSE 心跳与有效期检查只看内存，不进行周期 SQL 续期。

新建请求仍先由 CLUSTER_SSE_CONNECT_RPS（默认 10/s）和总 API 并发保护。SQL 查询还受 API DB 连接预算保护；无空闲 SQL 名额或 DB 故障时拒绝建连。SSE 登记统计只读取小型 sse_connections 表，过期行在后续建连时分批清理，不扫描会话或事件历史。减少重连频率可调整 EVENT_RECONNECT_SECONDS，但故障占位窗口也会随之增大。

本项目不部署或调参线上托管 Redis；原生 Cluster 用 REDIS_CLUSTER_MODE=1，代理入口用 0。状态／会话多键 Lua 的键有一致 hash tag，唤醒操作不使用跨 slot 事务。

## 供应商在途额度 30

`PROVIDER_INFLIGHT_LIMIT=30` 是所有 API、导演及媒体 Worker 共用的供应商未决请求总上限。它通过 `media_admission` 的 provider 行锁与 `ix_provider_state` 有界读取保护，单次最多读取 30 行；不是每个实例各 30 个。提交速率 `PROVIDER_REQUESTS_PER_MINUTE` 和单任务 `GENERATION_CONCURRENCY` 独立配置，不随此次扩容改变。SQL、Redis 和队列协议无变更，无数据库迁移。

发布前备份正式配置并记录未决请求的原始标识、任务和有效租约；同步代码后将正式 runtime.env 的同名值设为 30，重启读取该额度的 API、导演和媒体 Worker，逐一核对进程实际值和同角色配置一致性。模型网关及 Indexer 不参与这个额度的读取，无需为此重启。保留回退配置；恢复旧额度只限制新提交，不能清除超过旧上限的原在途请求。部署后核对原请求标识、恢复查询、清理与服务健康。

`check_distributed_faults.py` 的 8／30 基线用同样 32 次提交、两个独立进程、真实隔离 MySQL 与本机 HTTP 供应商替身验证总额度、超额等待、unknown 占位、释放后下一批准入和原请求只查询。每分钟额度在该测试中设为 100 以隔离在途约束。该证据不代表真实供应商的 30 并发吞吐认证；线上实际付费 case 继续独立执行。十万用户入口、线程及连接预算不提高，在途查询仍有界。

生成 CLI 的受限子进程环境须显式继承已校验的 PROVIDER_INFLIGHT_LIMIT、PROVIDER_REQUESTS_PER_MINUTE 和 PROVIDER_ASSET_RECOVERY_PAGES；只检查父 Worker 环境不能证明覆盖值生效。未知提交在生图和生视频适配器中均先于素材策略中止回退；不清除原 SQL 占位。回归使用 check_generation_batch 的三档路由、真实 SQL 账本与受控上游；连续执行两次只允许一次未知提交，满额时上游调用为零。发布该修复需重启全部生成 Worker 并核对原未决标识、续办、额度与日志；API／导演调用相同共享 CLI 模块的实例同步更新，数据库无迁移。

2026-12-15：每会话限额从 1 调至 2，账号总限额仍为 2，集群仍为 32；两个 API 各 16。正常 focus 不再关闭健康连接，真实关闭增加短暂退避。改动证据与恢复见 [SSE 重连修复](SSE_RECONNECT_20261215.md)。

## 提交短时突发与首次发送

CLUSTER_SUBMIT_RATE_BURST 默认集群额外 8；两个 API 各容纳 1 + 8 // 2 = 5 个提交令牌，每秒仍各补充 5 个。两 API 初始最多共 10 个，随后合计最多每秒补充 10 个；长时间空闲不会无限积累。每实例第六次立即提交受限。账号、队列、并发、SQL 和供应商预算保持原约束，其他 API 类别使用原突发配置。实际额度由 /api/limits 的 local_submit_rate_burst、local_submit_rps 提供。回退把额外值设为 0 并重启 API，不修改原任务或请求身份。专项证据见 [首次发送限流修复](SUBMIT_BURST_20261215.md)。

普通写类使用 CLUSTER_WRITE_RATE_BURST=32，双 API 每实例桶容量 17，每秒仍补充 10；覆盖默认 8 个附件的 16 次申请/完成。/api/limits 暴露 local_write_rps 与 local_write_rate_burst。并发请求仍先受普通槽位与控制预留保护；即使桶有余额，也不能挤占取消通道。其余入口审视结果及证据见同一专项说明。
