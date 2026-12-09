# 完整运行配置参考

本表覆盖 shared/runtime_config.py 中全部受类型和范围校验的控制参数。所有名称均加 `XIAOBAI_` 前缀；默认值来自代码，不等于线上环境覆盖值。

同类型服务发布完全相同的配置。计数以集群进程或入口实例为单位；本地份额向下取整，余数不分配。新增参数必须同时补充本表解释，生成器会检查遗漏。

时间参数的单位见说明；字节数为原始字节，token 不是字符数。环境文件变更后重启受影响的服务；Nginx 参数需要重新生成配置、执行 nginx -t 并重载。浏览器间隔由 API 下发，页面刷新后生效。

配置加载顺序见 shared/configure.sh：MySQL 基础文件 → runtime.env → sandbox-agent.env → 对应服务 env → storage.env，后加载的同名变量覆盖前面的值。不要给同类型实例设置不同控制额度。

## 集中素材库

| 参数（省略 XIAOBAI_） | 代码默认值 | 合法范围 | 作用范围 | 含义 |
| --- | ---: | --- | --- | --- |
| `LIBRARY_DEFAULT_ADMIN` | 1 | 0～1 | 单任务／单进程调度 | 素材库默认记录管理权限：1（默认）允许已登录用户查询全部上传记录；0 时只有名单用户可查询全部记录。无论此值及管理员名单如何，修改／删除均严格限定原上传者，不能越权；删除始终为软删除。 |
| `LIBRARY_UPLOAD_STALE_SECONDS` | 900 | 60～86400 | 单任务／单进程调度 | 未结束的上传记录超过此秒数没有更新时，展示为上传中断并提示重新上传；默认 900 秒，用于识别连接或进程中断的记录，不是处理事务的强制超时。 |
| `LIBRARY_SYNC_ENABLED` | 0 | 0～1 | 单任务／单进程调度 | 集中素材库开关：0 使用原本机模板目录；初始导入并验证后设 1，API、导演和媒体服务从线上版本同步本机镜像。 |
| `LIBRARY_SYNC_SECONDS` | 60 | 5～86400 | 单任务／单进程调度 | 每个服务进程独立缓存的同步检查间隔秒数；本进程上一轮未结束则跳过顺延，不与其他进程共享缓存；各实例配置相同。 |
| `LIBRARY_MAX_PACKAGE_BYTES` | 536870912 | 1024～5368709120 | 单任务／单进程调度 | 上传 ZIP 包的最大字节数，默认 512 MiB；流式接收时检查，不将整个包载入内存。 |
| `LIBRARY_MAX_EXPANDED_BYTES` | 2147483648 | 1024～21474836480 | 单任务／单进程调度 | 单素材包解压后总字节上限，默认 2 GiB；解压前按 ZIP 文件表累计，并检查实际输出大小。 |
| `LIBRARY_MAX_RELEASE_BYTES` | 8589934592 | 1024～107374182400 | 单任务／单进程调度 | 一个完整素材版本的解压总字节上限，默认 8 GiB；超限保留现有版本，不激活新目录。 |
| `LIBRARY_MAX_FILES` | 10000 | 1～100000 | 单任务／单进程调度 | 每个 ZIP 素材包允许的文件表条目总数，包含目录；默认 10000。 |
| `LIBRARY_METADATA_BYTES` | 2097152 | 1024～16777216 | 单任务／单进程调度 | 单素材 manifest／JSON 数据文件的最大字节数，默认 2 MiB；不限制自动生成的全库索引。 |
| `LIBRARY_PREVIEW_BYTES` | 8388608 | 1024～67108864 | 单任务／单进程调度 | 自动提取的预览图片最大字节数，默认 8 MiB；超过时仍可上传素材包，但不生成该预览。 |

## 部署拓扑

| 参数（省略 XIAOBAI_） | 代码默认值 | 合法范围 | 作用范围 | 含义 |
| --- | ---: | --- | --- | --- |
| `API_INSTANCE_COUNT` | 1 | 1～1024 | 集群配置／按部署数计算 | 集群 API 进程总数；用于均分 API 请求额度，按进程计，不按主机计。 |
| `INGRESS_INSTANCE_COUNT` | 1 | 1～1024 | 兼容解析，不再限流 | 兼容旧入口配置保留；不参与 API 限速、并发或 SSE 连接份额计算。 |
| `DSH_WORKER_COUNT` | 3 | 0～64 | 集群配置／按部署数计算 | 集群 Python 导演 Worker 总数；用于均分对话并发和原生 Harness 总数；0 表示部署侧停用该角色。 |
| `EDIT_WORKER_COUNT` | 2 | 0～64 | 集群配置／按部署数计算 | 集群剪辑 Worker 总数；用于计算每进程领取和观察线程数。 |
| `GENERATION_WORKER_COUNT` | 2 | 0～64 | 集群配置／按部署数计算 | 集群生成 Worker 总数；用于计算每进程领取和观察线程数。 |

## API 与浏览器

| 参数（省略 XIAOBAI_） | 代码默认值 | 合法范围 | 作用范围 | 含义 |
| --- | ---: | --- | --- | --- |
| `CLUSTER_SSE_CONNECTION_LIMIT` | 32 | 1～100000 | 集群共享硬限制 | 集群 SSE 长连接总上限，由 Redis 原子租约统一计数；API 还按进程数均分本地连接上限，不依赖 Nginx。 |
| `SSE_OWNER_CONNECTION_LIMIT` | 2 | 1～100 | 跨实例账号额度 | 同账号跨 API 实例允许的 SSE 连接数；超出返回 429，不影响任务继续执行。 |
| `SSE_CONVERSATION_CONNECTION_LIMIT` | 1 | 1～100 | 跨实例对话额度 | 同对话跨实例允许的 SSE 连接数，限制多标签页重复订阅；超出返回 429。 |
| `SSE_LEASE_SECONDS` | 45 | 3～300 | 每条 SSE 租约 | SSE 连接租约秒数；实例崩溃后最迟等到最后一次续租的此期限回收名额。 |
| `SSE_RENEW_SECONDS` | 10 | 1～60 | 每条 SSE 租约 | 每条 SSE 独立续租间隔秒数；必须小于租约的一半；续租失败结束流，不无配额继续推送。 |
| `SSE_RETRY_SECONDS` | 30 | 5～300 | SSE 拒绝响应 | SSE 配额不足或不可用时的 Retry-After 秒数；与普通提交的 QUEUE_RETRY_SECONDS 分开。 |
| `CLUSTER_SSE_CONNECT_RPS` | 10 | 1～10000 | 集群配置／按部署数计算 | 集群 SSE 新建连接的每秒速率预算；API 按 API_INSTANCE_COUNT 向下均分，在登录查库前检查。 |
| `SSE_CONNECT_IP_RPS` | 2 | 1～100 | 兼容解析，不再限流 | 兼容旧配置保留；Nginx 限流已回退，此参数不再生效；API 不信任未经验证的客户端 IP 请求头。 |
| `BROWSER_SSE_RETRY_MS` | 30000 | 1000～300000 | 浏览器页面 | SSE 异常或拒绝后的首次退避基准毫秒数；连续失败翻倍，最后再加 0–100% 抖动。 |
| `BROWSER_SSE_RETRY_MAX_MS` | 120000 | 1000～600000 | 浏览器页面 | SSE 异常退避基准的最大毫秒数；抖动后实际间隔最多为此值的两倍；连接成功后重置失败计数。 |
| `BROWSER_SSE_RECONNECT_MS` | 1000 | 500～10000 | 浏览器页面 | 正常连接到期轮换时的短重连基准毫秒数；与异常退避区分，避免正常轮换丢失长时间进度。 |
| `LIVE_CACHE_SECONDS` | 300 | 5～3600 | 共享 Redis 缓存 | 会话活动状态的 Redis 缓存最长有效秒数；事件提交后立即失效，不等待 TTL。 |
| `LIVE_AUTH_CACHE_SECONDS` | 300 | 5～3600 | 共享 Redis 缓存 | 轻量状态接口的登录缓存秒数；不超过真实会话有效期；退出登录撤销，数据库外部直接删除存在该时长的延迟。 |
| `LIVE_CACHE_LOCK_SECONDS` | 15 | 1～120 | 共享 Redis 缓存 | 冷状态快照的 Redis 分布式锁秒数；并发请求遇锁退避，不同时回查 MySQL。 |
| `BROWSER_QUEUE_POLL_MS` | 15000 | 1000～120000 | 浏览器页面 | 已受理、排队中会话的状态检查基准毫秒数；实际间隔为基准的 1–2 倍，主要读 Redis。 |
| `BROWSER_IDLE_POLL_MS` | 60000 | 5000～300000 | 浏览器页面 | 空闲会话的状态检查基准毫秒数；实际间隔为基准的 1–2 倍；不建立 SSE。 |
| `CLUSTER_API_REQUEST_LIMIT` | 0 | 0～10000 | 集群配置／按部署数计算 | 集群 API 请求并发预算；0 为自动：ceil(CLUSTER_SUBMIT_RPS × API_TARGET_SECONDS) + CLUSTER_API_RESERVED_REQUESTS；正整数直接覆盖总量。每 API 进程向下均分，不包含响应头返回后的流传输时长。 |
| `CLUSTER_API_RESERVED_REQUESTS` | 16 | 0～10000 | 集群配置／按部署数计算 | API 总预算中预留给查任务、取消、事件和下载的份额；普通请求额度为总额度减预留额度。 |
| `API_TARGET_SECONDS` | 2.0 | 0.05～60.0 | 单任务／单进程调度 | 自动推导 API 并发额度时采用的可容忍请求处理时长，单位秒，默认 2 秒。仅用于容量计算，不强制取消数据库事务；显式配置并发总量后不参与计算。 |
| `CLUSTER_API_RATE_BURST` | 0 | 0～100000 | 集群配置／按部署数计算 | API 每类限速额外立即放行的集群突发量；按 API 进程数向下均分后，再加每进程 1 个基础令牌。默认 0，速率 10 时单进程约每 100ms 放行一次，空闲不积攒额外突发。区别于 Nginx 的 CLUSTER_INGRESS_BURST。 |
| `MAX_INPUT_FILES` | 8 | 1～100 | 每条消息／每次剪辑请求 | 每条消息或剪辑请求最多附带的文件数。 |
| `MAX_UPLOAD_BYTES` | 1073741824 | 1～5368709120 | 单个上传文件 | 单个上传文件的最大字节数；仍受入口 client_max_body_size 限制。 |
| `MAX_MESSAGE_CHARS` | 24000 | 1～100000 | 每条消息 | 单条用户消息允许的最大字符数。 |
| `LOGIN_SESSION_SECONDS` | 43200 | 60～604800 | 每个登录会话 | 登录 Cookie 和数据库会话的有效秒数。 |
| `EVENT_BATCH_SIZE` | 200 | 1～1000 | 每次事件查询／每条运行中 SSE | 一次 MySQL 事件查询最多读取的记录数；历史接口分页和 SSE 补历史共用。 |
| `EVENT_POLL_SECONDS` | 30.0 | 0.05～60.0 | 每次事件查询／每条运行中 SSE | 运行中 SSE 的兜底查询间隔秒数；Redis 通知会提前唤醒，不等待该间隔。 |
| `EVENT_HEARTBEAT_SECONDS` | 10 | 1～60 | 每次事件查询／每条运行中 SSE | SSE 保活消息间隔秒数；心跳本身不查询数据库。 |
| `EVENT_RECONNECT_SECONDS` | 60 | 5～120 | 每次事件查询／每条运行中 SSE | 单条 SSE 最大连接时长秒数；到期重连并重新校验登录。 |
| `BROWSER_REQUEST_TIMEOUT_MS` | 15000 | 100～120000 | 浏览器页面 | 浏览器发送消息等请求的超时毫秒数；超时不等于任务未受理，重试仍用原 request_id。 |
| `BROWSER_ACTION_TIMEOUT_MS` | 90000 | 100～600000 | 浏览器页面 | 浏览器等待工作台操作结果的最长毫秒数；到期提示排队，不取消后台任务。 |
| `BROWSER_ACTION_POLL_MS` | 450 | 50～30000 | 浏览器页面 | 工作台操作结果检查间隔毫秒数；区别于普通会话的 Redis 状态轮询。 |
| `BROWSER_ACTIVITY_POLL_MS` | 60000 | 250～120000 | 浏览器页面 | 首页会话列表刷新基准毫秒数；实际间隔为基准的 1–2 倍；后台标签页跳过；此接口仍查询 MySQL。 |

## 调度与会话生命周期

| 参数（省略 XIAOBAI_） | 代码默认值 | 合法范围 | 作用范围 | 含义 |
| --- | ---: | --- | --- | --- |
| `DSH_TOOL_TIMEOUT_SECONDS` | 720 | 60～7200 | 每次导演工具执行／桥接 | 导演工具执行及桥接等待秒数；须覆盖文档预处理和 VISION_TIMEOUT_SECONDS，并留出回传余量，避免识别请求被外层提前截断。 |
| `CLUSTER_DSH_HARNESS_COUNT` | 3 | 1～1024 | 集群配置／按部署数计算 | 集群原生 DS Harness 总数；每导演 Worker 按总数除以部署数向下取整，余数不分配；不能少于启用的 Worker 数。 |
| `DSH_SUPERVISOR_SECONDS` | 2 | 1～30 | 每个原生 Harness | 每个原生 Harness 进程的退出检测间隔秒数；也清理 SDK 未被会话订阅消费的生命周期通知。 |
| `DSH_RESTART_MAX_SECONDS` | 30 | 1～120 | 每个原生 Harness | 原生进程连续启动失败时的最大退避秒数；不是对话执行超时。 |
| `DSH_SESSION_CLOSE_SECONDS` | 15 | 1～120 | 单会话控制 RPC | 单会话取消、释放及相关控制 RPC 的等待秒数；超时不会转为关闭整个共享进程。 |
| `CLUSTER_MEDIA_ADMISSION_SLOTS` | 4 | 0～8192 | 集群配置／按部署数计算 | 每个媒体角色在集群内的新任务处理线程预算；生成、剪辑分别拥有一份，再按各自进程数均分。 |
| `CLUSTER_MEDIA_POLL_SLOTS` | 8 | 0～8192 | 集群配置／按部署数计算 | 每个媒体角色在集群内查询和回收在途任务的线程预算；生成、剪辑分别均分；不是远端任务数量。 |
| `CLUSTER_DIRECTOR_CONCURRENCY` | 3 | 1～1024 | 集群配置／按部署数计算 | 集群同时运行的导演轮次硬上限，由 MySQL 检查；本地线程数为总量除以导演部署数向下取整。 |
| `DIRECTOR_OWNER_CONCURRENCY` | 2 | 1～128 | 单任务／单进程调度 | 同账号跨不同对话的导演轮次并发上限，默认 2，由 MySQL 账号锁复核；同一对话仍串行，且仍受集群导演总并发限制。1 可恢复旧的跨对话串行行为。 |
| `QUEUE_DIALOGUE_LIMIT` | 90 | 1～100000 | 集群共享硬限制 | 集群已受理的用户提交类导演轮次总上限，包含排队和运行；内部结果续接轮次保留通道。 |
| `QUEUE_GENERATION_LIMIT` | 20 | 1～100000 | 集群共享硬限制 | 集群已受理的生成任务总上限，包含排队和运行。 |
| `QUEUE_EDITING_LIMIT` | 20 | 1～100000 | 集群共享硬限制 | 集群已受理的非生成媒体任务总上限，包含排队和运行。 |
| `QUEUE_OWNER_LIMIT` | 2 | 1～100 | 跨实例账号额度 | 同账号、同队列类别的已受理额度，包含排队和运行；对话、生成、剪辑分别计数。 |
| `QUEUE_RETRY_SECONDS` | 30 | 5～300 | 队列等待与重试 | 过载响应 Retry-After 秒数；浏览器等待此值的 1–2 倍；后台生成遇本地容量限制也按此延后。 |
| `QUEUE_MAX_WAIT_SECONDS` | 900 | 30～86400 | 队列等待与重试 | 导演队列最大等待秒数；取任务时超时标失败；最老排队项达到该值时暂停该类新准入。 |
| `QUEUE_GENERATION_MAX_WAIT_SECONDS` | 1800 | 30～86400 | 队列等待与重试 | 生成队列最大等待秒数；不限制已经运行的远端生成时长。 |
| `QUEUE_EDITING_MAX_WAIT_SECONDS` | 900 | 30～86400 | 队列等待与重试 | 剪辑队列最大等待秒数；不限制已运行任务的执行时长。 |
| `PROVIDER_INFLIGHT_LIMIT` | 8 | 1～10000 | 集群共享硬限制 | 集群上游在途请求上限；已受理、正在提交和受理未知均占位；完成或明确拒绝后释放。 |
| `PROVIDER_REQUESTS_PER_MINUTE` | 20 | 1～10000 | 集群共享硬限制 | 集群滚动一分钟内允许的新生成提交数，由 MySQL 提交意图记录统一计数；查询原任务不算新提交。 |
| `MEDIA_ADMISSION_SLOTS` | 2 | 0～128 | 兼容解析，已不分配额度 | 旧版兼容参数；当前线程数由 CLUSTER_MEDIA_ADMISSION_SLOTS 计算，此值不再用于线程分配。 |
| `MEDIA_POLL_SLOTS` | 4 | 0～128 | 兼容解析，已不分配额度 | 旧版兼容参数；当前线程数由 CLUSTER_MEDIA_POLL_SLOTS 计算，此值不再用于线程分配。 |
| `MEDIA_OWNER_CONCURRENCY` | 1 | 1～128 | 跨实例账号额度 | 同账号同时运行的媒体任务数，生成和剪辑合计；不是每个进程各一份。 |
| `GENERATION_CONCURRENCY` | 2 | 1～64 | 单个生成任务内部 | 单个生成任务内部同时处理的镜头数；还受上游全局在途和提交速率约束。 |
| `MEDIA_CLAIM_SECONDS` | 0.25 | 0.05～30.0 | 每个媒体 Worker | 媒体进程检查可领取任务的循环间隔秒数。 |
| `DSH_CLAIM_SECONDS` | 0.5 | 0.05～30.0 | 每个导演 Worker | 导演空闲领取的兜底间隔秒数；Redis 新任务通知可提前唤醒。 |
| `REDIS_WAKE_IO_SECONDS` | 0.2 | 0.02～5.0 | Redis 唤醒通道／Worker 通知连接 | 导演 Redis 通知连接与写入操作的基础超时秒数。 |
| `REDIS_WAKE_STREAM_MAX` | 10000 | 100～1000000 | Redis 唤醒通道／Worker 通知连接 | 导演唤醒 Redis Stream 的近似最大条数；任务本体仍在 MySQL。 |
| `REDIS_WAKE_STREAM_TTL_SECONDS` | 86400 | 60～604800 | Redis 唤醒通道／Worker 通知连接 | 导演唤醒 Stream 的过期秒数；不是任务有效期。 |
| `DSH_CANCEL_POLL_SECONDS` | 0.25 | 0.05～30.0 | 每轮运行中导演对话 | 每轮导演对话检查取消请求和租约是否仍有效的间隔秒数。 |
| `MEDIA_LEASE_SECONDS` | 45 | 3～600 | 每个媒体或清理任务租约 | 媒体任务及清理任务租约有效秒数；失效后允许其他 Worker 接管。 |
| `DSH_LEASE_SECONDS` | 45 | 3～600 | 每个导演对话租约 | 导演对话租约有效秒数；用于防止同一对话被多个 Worker 同时执行。 |
| `LEASE_HEARTBEAT_SECONDS` | 10 | 1～120 | 每份运行中租约 | 运行任务续租间隔秒数；必须严格小于导演和媒体租约有效期。 |
| `SANDBOX_POLL_SECONDS` | 1 | 1～300 | 单任务／单进程调度 | 剪辑任务查询沙箱执行状态的间隔秒数。 |
| `GENERATION_POLL_SECONDS` | 5 | 1～300 | 单任务／单进程调度 | 生成任务查询已受理上游状态的间隔秒数。 |
| `MEDIA_RETRY_SECONDS` | 6 | 1～300 | 单任务／单进程调度 | 媒体任务异常核对或恢复时延后再次处理的秒数。 |
| `MEDIA_COLLECTION_RETRY_SECONDS` | 5 | 1～300 | 单任务／单进程调度 | 结果回收失败后的重试间隔秒数。 |
| `MEDIA_COLLECTION_RETRIES` | 3 | 0～30 | 单任务／单进程调度 | 单个媒体任务结果回收允许的重试次数；不会重新生成一个新上游任务。 |
| `SANDBOX_CLEANUP_POLL_SECONDS` | 1 | 1～120 | 单任务／单进程调度 | 剪辑 Worker 检查沙箱回收队列的间隔秒数。 |
| `SANDBOX_CLEANUP_RETRY_SECONDS` | 30 | 1～600 | 单任务／单进程调度 | 删除或回收沙箱失败后的重试间隔秒数。 |

## API 速率与旧入口兼容项

| 参数（省略 XIAOBAI_） | 代码默认值 | 合法范围 | 作用范围 | 含义 |
| --- | ---: | --- | --- | --- |
| `CLUSTER_ENTRY_RPS` | 20 | 1～100000 | 兼容解析，不再限流 | 兼容旧配置保留；首页 Nginx 限流已回退，不再生效；首页与静态文件不占 API 业务额度。 |
| `CLUSTER_LOGIN_RPS` | 10 | 1～100000 | 集群配置／按部署数计算 | 集群登录每秒请求预算；API 按进程数向下均分，在鉴权前用本地内存计数。 |
| `CLUSTER_REGISTER_RPS` | 2 | 1～100000 | 集群配置／按部署数计算 | 集群注册每秒请求预算；API 按进程数向下均分，与登录和提交分别计数。某类速率小于进程数而分得 0 时，该类请求返回 503。 |
| `CLUSTER_SUBMIT_RPS` | 10 | 1～100000 | 集群配置／按部署数计算 | 集群消息、工作台操作及创建对话共用的每秒请求预算；API 按进程数向下均分，在鉴权前检查，不访问数据库或 Redis，不依赖 Nginx 限速。 |
| `CLUSTER_INGRESS_BURST` | 20 | 1～100000 | 兼容解析，不再限流 | 兼容旧配置保留；Nginx 限流已回退，不再生效；API 突发额度改用 CLUSTER_API_RATE_BURST。 |
| `INGRESS_IP_RPS` | 2 | 1～1000 | 兼容解析，不再限流 | 兼容旧配置保留；Nginx 的单 IP 写入限流已回退，不再生效；API 通过分类速率及 MySQL 账号任务额度保护提交。 |
| `ADMISSION_CACHE_SECONDS` | 5 | 1～60 | 单任务／单进程调度 | 可选 Nginx 缓存旧等待客户端的 API 内存可用提示的秒数；提示不查 MySQL 或 Redis，不保证提交成功。新客户端直接重试受保护的提交接口，不查询此提示。 |

## 沙箱与模型网关

| 参数（省略 XIAOBAI_） | 代码默认值 | 合法范围 | 作用范围 | 含义 |
| --- | ---: | --- | --- | --- |
| `VISION_TIMEOUT_SECONDS` | 600 | 1～3600 | 每次宿主机图片识别 | 宿主机图片识别接口的连接／读取等待秒数，默认 600 秒；用于 read_file 图片验收，不改变生图或视频生成任务时限。 |
| `SANDBOX_CAPACITY` | 12 | 1～1000 | 集群共享硬限制 | 集群 Agent/脚本剪辑沙箱占用上限；运行和尚未完成清理的占用均计入。 |
| `SANDBOX_TASK_SECONDS` | 420 | 15～7200 | 单沙箱任务／单网关请求 | 单个沙箱任务允许执行的最长秒数。 |
| `SANDBOX_TTL_BUFFER_SECONDS` | 240 | 30～3600 | 单沙箱任务／单网关请求 | 在任务执行时限之外追加的沙箱保活秒数，为核对和回收留余量。 |
| `SANDBOX_ALLOCATION_GRACE_SECONDS` | 90 | 1～900 | 单沙箱任务／单网关请求 | 沙箱分配状态不确定时，额外等待核对的秒数。 |
| `SANDBOX_MAX_INPUT_BYTES` | 2147483648 | 1～10737418240 | 单沙箱任务／单网关请求 | 一个沙箱任务选中的输入素材总字节数上限。 |
| `SANDBOX_CODE_TIMEOUT_SECONDS` | 90 | 1～3600 | 单沙箱任务／单网关请求 | 沙箱内一次脚本或命令执行的超时秒数。 |
| `SANDBOX_DSH_TIMEOUT_SECONDS` | 130 | 1～3600 | 单沙箱任务／单网关请求 | 沙箱内一次 DeepSeek 请求的超时秒数；与宿主机导演超时不同。 |
| `SANDBOX_REQUEST_BUDGET` | 70 | 1～10000 | 单沙箱任务／单网关请求 | 单个沙箱任务的模型调用次数预算。 |
| `SANDBOX_TOKEN_BUDGET` | 450000 | 1～100000000 | 单沙箱任务／单网关请求 | 单个沙箱任务的模型 token 总预算，包含请求预留与用量结算。 |
| `SANDBOX_EVENT_BYTES` | 2097152 | 65536～16777216 | 单沙箱任务／单网关请求 | 单个沙箱任务执行日志允许回收的最大字节数。 |
| `GATEWAY_MAX_REQUEST_BYTES` | 8388608 | 1024～67108864 | 单沙箱任务／单网关请求 | 模型网关接收单次模型请求的最大字节数。 |
| `GATEWAY_CONNECT_SECONDS` | 8 | 1～60 | 单沙箱任务／单网关请求 | 模型网关连接上游的超时秒数。 |
| `GATEWAY_READ_SECONDS` | 120 | 1～3600 | 单沙箱任务／单网关请求 | 模型网关读取上游响应的超时秒数。 |
| `SANDBOX_GATEWAY_TIMEOUT_SECONDS` | 125 | 1～3600 | 单沙箱任务／单网关请求 | 沙箱客户端等待模型网关响应的超时秒数。 |
| `GATEWAY_MAX_OUTPUT_TOKENS` | 32768 | 1～1000000 | 单沙箱任务／单网关请求 | 网关允许单次模型请求预留的最大输出 token 数。 |
| `GATEWAY_DEFAULT_OUTPUT_TOKENS` | 16384 | 1～1000000 | 单沙箱任务／单网关请求 | 模型客户端未指定输出上限时，网关使用的默认 token 数。 |
| `GATEWAY_DEEPSEEK_OUTPUT_TOKENS` | 8192 | 1～1000000 | 单沙箱任务／单网关请求 | 沙箱 DeepSeek 请求使用的输出 token 上限。 |
| `GATEWAY_CACHE_READ_PERCENT` | 10 | 0～100 | 单沙箱任务／单网关请求 | 缓存读取输入 token 折算为预算 token 时使用的百分比。 |
| `GATEWAY_CACHE_WRITE_PERCENT` | 125 | 0～500 | 单沙箱任务／单网关请求 | 缓存写入 token 折算为预算 token 时使用的百分比。 |
| `DSH_PROXY_MAX_REQUEST_BYTES` | 16777216 | 1024～67108864 | 单个导演模型 HTTP 请求 | 宿主机导演模型转发器接收单次请求的最大字节数。 |
| `DSH_PROXY_CONNECT_SECONDS` | 8 | 1～60 | 单个导演模型 HTTP 请求 | 导演模型转发器连接上游的超时秒数。 |
| `DSH_PROXY_READ_SECONDS` | 180 | 1～3600 | 单个导演模型 HTTP 请求 | 导演模型转发器读取上游响应的超时秒数。 |
| `DSH_PROXY_WRITE_SECONDS` | 45 | 1～3600 | 单个导演模型 HTTP 请求 | 导演模型转发器向上游写入请求的超时秒数。 |
| `DSH_PROXY_POOL_SECONDS` | 5 | 1～300 | 单个导演模型 HTTP 请求 | 导演模型转发器等待 HTTP 连接池可用连接的超时秒数。 |

## 数据库、存储与解析

| 参数（省略 XIAOBAI_） | 代码默认值 | 合法范围 | 作用范围 | 含义 |
| --- | ---: | --- | --- | --- |
| `DB_CONNECT_TIMEOUT` | 5 | 1～120 | 单连接／单次传输或解析 | 新建 MySQL 连接的超时秒数。 |
| `DB_READ_TIMEOUT` | 8 | 1～600 | 单连接／单次传输或解析 | 一次 MySQL 读取操作的超时秒数。 |
| `DB_WRITE_TIMEOUT` | 8 | 1～600 | 单连接／单次传输或解析 | 一次 MySQL 写入操作的超时秒数。 |
| `UPLOAD_URL_TTL_SECONDS` | 900 | 10～604800 | 单连接／单次传输或解析 | 对象存储签名上传地址的有效秒数。 |
| `DOWNLOAD_URL_TTL_SECONDS` | 900 | 10～604800 | 单连接／单次传输或解析 | 对象存储签名下载地址的有效秒数。 |
| `OBJECT_STREAM_CHUNK_BYTES` | 1048576 | 4096～16777216 | 单连接／单次传输或解析 | API 流式传输对象时每个数据块的字节数。 |
| `OBJECT_TRANSFER_CONCURRENCY` | 2 | 1～64 | 单连接／单次传输或解析 | 单次 S3 传输内部的并发数；不是集群传输总并发。 |
| `OBJECT_TRANSFER_IO_QUEUE` | 4 | 1～128 | 单连接／单次传输或解析 | S3 传输内部允许缓冲的数据块数量。 |
| `BOS_CONNECT_TIMEOUT` | 5 | 1～120 | 单连接／单次传输或解析 | 对象存储 SDK 的连接超时秒数。 |
| `BOS_READ_TIMEOUT` | 30 | 1～600 | 单连接／单次传输或解析 | 对象存储 SDK 的读取超时秒数。 |
| `BOS_RETRIES` | 2 | 0～10 | 单连接／单次传输或解析 | 对象存储 SDK 的最大重试参数；不改变任务准入额度。 |
| `TRANSFER_SECONDS` | 115 | 1～7200 | 单连接／单次传输或解析 | 一次外部文件导入或导出的总时限秒数。 |
| `TRANSFER_SOCKET_SECONDS` | 15 | 1～600 | 单连接／单次传输或解析 | 外部文件传输 socket 的超时秒数。 |
| `TRANSFER_MAX_REDIRECTS` | 4 | 0～20 | 单连接／单次传输或解析 | 外部文件下载最多跟随的 HTTP 重定向次数。 |
| `DOCUMENT_TEXT_BYTES` | 67108864 | 1024～268435456 | 单连接／单次传输或解析 | 文档解析允许输出的最大文本字节数。 |
| `DOCUMENT_PREVIEW_BYTES` | 2097152 | 1024～33554432 | 单连接／单次传输或解析 | 文档预览输出的最大字节数。 |
| `DOCUMENT_TIMEOUT_SECONDS` | 55 | 1～600 | 单连接／单次传输或解析 | 单个文档解析任务的超时秒数。 |
| `HEIF_TIMEOUT_SECONDS` | 30 | 1～600 | 单连接／单次传输或解析 | HEIF 图片预览转换的超时秒数。 |

## 校验和查看实际值

先加载对应服务环境，再运行：

```bash
service=dsh-worker source shared/configure.sh
.venv/bin/python -m shared.runtime_config --check
.venv/bin/python -m shared.runtime_config --get DSH_WORKER_COUNT CLUSTER_DSH_HARNESS_COUNT CLUSTER_DIRECTOR_CONCURRENCY
```

租约续租间隔必须小于租约时长，API 预留不能超过总请求额度，集群 Harness 总数不能小于启用的导演 Worker 数。所有配置的合法范围都在启动时校验。

SSE 租约须大于两倍续租间隔；浏览器异常退避基准须覆盖 SSE Retry-After，最大退避须覆盖基准；SSE 连接预算不能小于 API 进程数。SSE 名额与 API 请求处理额度独立。

本文由 `PYTHONPATH=. .venv/bin/python scripts/render_config_reference.py` 输出。服务地址、模型选择及凭证等非数值配置见 [SERVICE_CONFIGURATION.md](SERVICE_CONFIGURATION.md)。
