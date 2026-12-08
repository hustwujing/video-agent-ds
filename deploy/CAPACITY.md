# 等待室与集群容量配置

统一参数见 `deploy/runtime.env.example`，部署时由 `shared/configure.sh` 加载 `.data/runtime.env`。
全部 API、导演、生成和剪辑进程必须访问同一 MySQL、同一 Redis，并使用一致的集群总量配置。
Redis 仅负责通知；队列、幂等、租约、集群执行上限由 MySQL 保证。

## 集群总量和实例数

`API_INSTANCE_COUNT`、`INGRESS_INSTANCE_COUNT`、`DSH_WORKER_COUNT`、`GENERATION_WORKER_COUNT`、
`EDIT_WORKER_COUNT` 都是整个集群相应角色的**进程总数**，不是每台机器的副本数。
所有同类型服务必须使用完全相同的配置，包括总量、部署数及其他控制参数，不配置实例编号。
现有 `worker_scale.py` 只管理本机 systemd，不能将集群进程数直接用于多台机器的本机扩容。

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
| CLUSTER_API_REQUEST_LIMIT / CLUSTER_API_RESERVED_REQUESTS | 按 API 进程数分摊；后者留给查任务、取消、事件和下载请求；不计响应后的流传输时间 |
| CLUSTER_DIRECTOR_CONCURRENCY | MySQL 保证的集群运行对话数；每个 Python Worker 按总量除以部署数计算并发，再分配给本地原生 Harness 池 |
| CLUSTER_DSH_HARNESS_COUNT | 集群原生 Harness 总数；每 Worker 按总数除以 DSH_WORKER_COUNT 向下取整，内部自动分配会话，无实例编号 |
| CLUSTER_MEDIA_ADMISSION_SLOTS / CLUSTER_MEDIA_POLL_SLOTS | 按相应媒体角色进程数分摊本地领取、观察线程；两个角色各自使用一份总量 |
| SANDBOX_CAPACITY | 集群沙箱上限，保留现有 MySQL 占用计数 |
| PROVIDER_INFLIGHT_LIMIT / PROVIDER_REQUESTS_PER_MINUTE | 集群上游在途总数、每分钟提交数；事务串行检查；未知受理意图保守占位 |
| CLUSTER_ENTRY_RPS / CLUSTER_LOGIN_RPS / CLUSTER_REGISTER_RPS / CLUSTER_SUBMIT_RPS | 按入口实例数分摊 Nginx 速率 |
| CLUSTER_INGRESS_BURST / INGRESS_IP_RPS | 分摊全局突发额度、每入口每 IP 限速；取消不消耗提交入口额度 |
| ADMISSION_CACHE_SECONDS | Nginx 轻量准入状态缓存时间 |
| EVENT_POLL_SECONDS / EVENT_HEARTBEAT_SECONDS / EVENT_RECONNECT_SECONDS | SSE 丢通知补查、心跳、重新认证的间隔 |
| BROWSER_ACTIVITY_POLL_MS | 会话列表刷新间隔；后台标签页停止刷新，前台加随机抖动 |

旧的 MEDIA_ADMISSION_SLOTS / MEDIA_POLL_SLOTS 为兼容配置解析保留，线程数改由集群配置计算。
`/api/limits` 返回当前 API 的部署数、集群队列上限与本地参考份额。
共享队列采用全局上限；本地参考份额不额外限制共享队列，避免空闲实例浪费容量。

## SSE 独立限额

`CLUSTER_SSE_CONNECTION_LIMIT` 默认 32，是所有 API 实例共用的 Redis 原子连接预算；每个 API 进程还按 API_INSTANCE_COUNT 均分本地额度，每个 Nginx 按 INGRESS_INSTANCE_COUNT 均分整个 SSE 请求生命周期的额度。这组名额独立于短 API 请求的 64 个处理额度，普通查询、取消和下载不占 SSE 名额。

`SSE_OWNER_CONNECTION_LIMIT=2`、`SSE_CONVERSATION_CONNECTION_LIMIT=1` 分别限制账号和对话的跨实例连接数。先验证身份及对话归属，再领取名额。个人／对话满返回 429，集群／本地满或状态服务不可用返回 503，均带 SSE_RETRY_SECONDS（默认 30 秒）控制的 Retry-After。

连接使用 Redis 服务端时间计时，SSE_LEASE_SECONDS（默认 45 秒）后过期，SSE_RENEW_SECONDS（默认 10 秒）独立续租。正常关闭、客户端断开或初始化失败都释放名额；实例退出或 Redis 通信失败时，遗留名额在最后续租后最多一个租约周期回收。续租失败的流停止继续查询与推送，旧租约不能续活，也不能释放替代连接。Redis 不可用时拒绝建立新 SSE。

入口另设 CLUSTER_SSE_CONNECT_RPS（默认 10 次/秒）和 SSE_CONNECT_IP_RPS（默认每入口每 IP 2 次/秒），使用入口公共突发额度。速率保护的是鉴权和初始查询，连接数保护的是长连接生命周期。Nginx 独立限额测试已验证 SSE 满额不占普通／取消接口的额度，但这不代表所有接口已有足够的流量保护。

异常重连从 BROWSER_SSE_RETRY_MS（默认 30 秒）指数退避，基准最大 BROWSER_SSE_RETRY_MAX_MS（默认 120 秒），最后加 0–100% 抖动；原生 EventSource 自动重连会被关闭。正常到期轮换使用 BROWSER_SSE_RECONNECT_MS（默认 1 秒）短延迟重新验证登录。完整响应在 EVENT_RECONNECT_SECONDS 加 EVENT_HEARTBEAT_SECONDS 内结束，覆盖慢接收方阻塞发送的情况。

服务端首帧也发送 EventSource retry 指令，降低仍使用原生自动重连的旧页面重试频率；未运行的会话补完历史后发送一次保活和终态再结束，兼容旧页面的历史恢复流程。完整的新退避与正常轮换行为在刷新页面后生效。

连接名额与短请求额度、数据库连接数不是同一指标。默认值为保守起步值，整体吞吐仍需混合负载压测。变更入口参数后重新生成 Nginx 配置并重载，变更 API 参数后重启 API，浏览器参数刷新页面后生效。

## 升级与验证步骤

导演共享进程及会话生命周期见 `deploy/DSH_CONCURRENCY.md`。`DSH_SUPERVISOR_SECONDS`、`DSH_RESTART_MAX_SECONDS`、`DSH_SESSION_CLOSE_SECONDS` 分别控制存活检查、最大重启退避和单会话释放超时。

工作台先通过 `/history` 分页恢复历史，再通过 `/activity` 判断是否连接 SSE。空闲状态每 60–120 秒检查，排队状态每 15–30 秒检查，均由 `BROWSER_IDLE_POLL_MS`、`BROWSER_QUEUE_POLL_MS` 配置。切到后台或关闭工作台时关闭 SSE；运行状态接收 SSE，读到终态游标后关闭。其他设备启动或完成的任务在下一次检查时恢复。

`/activity` 的会话状态和登录校验均优先读取 Redis。状态缓存由提交事务的事件失效，最长 `LIVE_CACHE_SECONDS` 秒；冷缓存由 Redis 分布式锁保护回查 MySQL，读取期间提交的新事件会阻止旧快照写回。登录缓存最长 `LIVE_AUTH_CACHE_SECONDS` 秒且不超过登录有效期，正常退出会写入撤销标记；数据库外部直接撤销会话最长存在该缓存时间的延迟。Redis 不可用时轻量状态接口返回 503，浏览器退避重试，不逐连接回查 MySQL；普通历史及任务操作仍按既有鉴权读取。SSE 首批事件复用建连时已读取的结果，不再重复查询。

1. 加载服务数据库配置后运行 `PYTHONPATH=. .venv/bin/python scripts/migrate_controls.py`，增加排队时间和公平调度表。
2. 为同类型服务发布完全相同的总量及部署数配置。旧 EVENT_POLL_SECONDS=0.5、BROWSER_ACTIVITY_POLL_MS=5000 需显式改为 30 和 60000，旧覆盖值会继续生效。
3. 运行 `PYTHONPATH=. .venv/bin/python scripts/render_ingress.py --output .data/ingress`，为所有入口发布相同的 nginx-http.conf（http 块）和 nginx.conf（server 块）。速率按每分钟请求数均分，支持小于每秒一次的本地配额。等待页复制至 `/var/lib/nginx/xiaobai-static/waiting.html`，供 Nginx 用户读取。
4. 执行 `nginx -t`，协调更新部署数并重启服务、重载入口。本地阈值依赖真实部署数准确；扩容前先向所有实例发布新的统一配置，避免新旧副本数长期混用，MySQL 的任务及上游硬上限独立兜底。
5. 用 `tests/test_capacity_config.py` 验证分摊，用 `tests/check_admission.py` 验证真实 Redis/MySQL。测试不调用付费生成服务。

默认值是保守启动值，不代表已验证十万人承载量。需要在独立环境逐级压测，观察数据库连接数、API P95、队列最老年龄、每分钟完成数后再调整。
当前等待室采用带抖动的竞争重试；已受理对话按账号最近调度时间公平领取，同一对话保持顺序。等待浏览器尚未持有严格 FIFO 放行票据。
状态缓存仅提供提示，实际提交仍在事务内重新检查容量；Redis 故障时 SSE 按配置补查 MySQL。
入口缓存和等待页默认位于 `/var/lib/nginx/`；可统一设置 `XIAOBAI_INGRESS_CACHE_ROOT`、`XIAOBAI_INGRESS_WAITING_ROOT` 后重新生成配置，将它们放在有可用空间的数据盘。缓存目录须允许 Nginx 用户写入，静态页目录须允许读取；缓存临时文件同盘写入。
部署记录位于本机 `.data/releases/`，不提交运行配置或凭证。
