# 服务地址、模型与凭证配置

数值控制项的完整默认值、范围及作用域见 [CONFIGURATION.md](CONFIGURATION.md)。本页说明其余部署配置。凭证没有可用的代码默认值，必须按部署环境提供，不提交到 GitHub。

`shared/configure.sh` 依次加载各节点本地的 `.data/mysql.env`、`.data/runtime.env`、`.data/sandbox-agent.env`、对应服务环境文件、`.data/storage.env`。后加载的同名变量覆盖前面的值。所有同类型实例使用内容相同的配置副本，但不得通过 NFS、CIFS、CephFS 等共享同一份配置文件或运行目录；跨节点只共享明确的 MySQL、Redis、Milvus 和对象存储服务。修改环境后重启对应服务。

图片和视频生成只通过[直连目录和报价](#图片和视频直连配置)执行。当前只有探测配置，未开放生产报价。部署不安装 UpDream CLI，不向服务或子进程提供旧生成账号、密钥与外部项目身份。仓内计划编译、本地预处理和视觉审看工具与供应商提交分开管理。

`XIAOBAI_GENERATION_INPUT_MAX_BYTES` 限制新单的私有[计划快照](providers/direct-snapshot.md)，默认 65536 字节。原件和结果按[输入](providers/direct-inputs.md)、[产物校验](providers/direct-outputs.md)和[私有归档](providers/direct-archive.md)逐项限制。只接受登记的结果域名，禁止重定向和通用导入工具的可信主机例外。回收时只核验原直连请求和平台对象，不迁移旧作品或补发任务。

## 路径、入口与日志

| 参数 | 默认值／要求 | 含义与生效位置 |
| --- | --- | --- |
| `XIAOBAI_DATA` | 项目 `.data` | 节点本地运行数据、环境文件、临时文件、缓存、轮转日志和运行 PID 根目录，默认必须与系统盘不同设备，并拒绝 NFS/CIFS/CephFS/GlusterFS/Lustre 等共享文件系统。每台主机使用自己的数据卷。 |
| `XIAOBAI_API_BIND` | `127.0.0.1` | API 监听地址，由 `api/start` 读取。 |
| `XIAOBAI_API_PORT` | `3458` | API 监听端口；Nginx upstream 必须与之匹配。 |
| `XIAOBAI_WEB_ORIGIN` | 请求的 base URL | 校验浏览器写请求 Origin 的允许源，例如部署站点的协议和域名，不包含业务路径。 |
| `XIAOBAI_COOKIE_PATH` | `/` | 登录 Cookie 的发送路径；站点挂在子路径时设置为该路径。 |
| `XIAOBAI_SECURE_COOKIE` | `0` | `1` 表示 Cookie 仅通过 HTTPS 发送；正式 HTTPS 站点应按实际入口配置。 |
| `XIAOBAI_LOG_LEVEL` | `INFO` | 应用日志级别；DEBUG 会启用额外诊断采集。 |
| `XIAOBAI_DIAGNOSTIC_STDERR` | 未设 | `1` 将诊断记录输出到 stderr，主要用于受控排障和子进程采集。 |
| `XIAOBAI_INGRESS_CACHE_ROOT` | 项目同级 `updream-video-ds-public/cache` | Nginx 准入状态缓存目录；必须可由 Nginx 用户写入，空间充足；同盘创建临时缓存文件。 |
| `XIAOBAI_INGRESS_WAITING_ROOT` | 项目同级 `updream-video-ds-public/static` | Nginx 等待页和 waiting.js 的目录；须允许 Nginx 读取。 |
| `XIAOBAI_INGRESS_FRONTEND_ROOT` | 项目同级 `updream-video-ds-public/frontend` | 当前入口节点本地的不可变前端目录；多入口分别发布相同 hash 的文件，不挂共享目录。由 Nginx 直接提供静态资源，必须可由本机 Nginx 用户读取。 |
| `XIAOBAI_INGRESS_LOG_ROOT` | 项目同级 `updream-video-ds-public/logs` | 本站 Nginx 错误日志目录，须位于数据盘；API 监督进程按 LOG_MAX_BYTES／LOG_BACKUP_COUNT 轮转。关闭本站逐请求 access log，API 仍记录受理请求结果和拒绝计数。 |
| `XIAOBAI_INGRESS_TEMP_ROOT` | 项目同级 `updream-video-ds-public/tmp` | 本站 Nginx client-body／proxy 临时目录，须位于数据盘并允许 Nginx 写入。 |

入口路径设置由 `scripts/render_ingress.py` 读取。变更后重新生成 Nginx 配置并复制 waiting.html、waiting.js 到等待页目录，执行 `nginx -t` 后重载；单独改环境文件不会自动重载 Nginx。

前端发布先运行 `PYTHONPATH=. .venv/bin/python scripts/publish_frontend.py --output /绝对路径/新版本目录`，再把 XIAOBAI_INGRESS_FRONTEND_ROOT 指向该完整目录，重新生成并重载 Nginx。发布器拒绝覆盖已有目录，避免正在访问的页面读到半份 HTML、CSS 或脚本。静态文件保留 CSP、安全头和 no-cache 响应头；BOSS 公共 origin 由渲染器从同一环境配置生成。API 内置的静态文件路由也不占业务请求容量，便于本地运行。

## MySQL 与 Redis

| 参数 | 默认值／要求 | 含义 |
| --- | --- | --- |
| `XIAOBAI_DB_HOST` | `127.0.0.1` | MySQL 主机；各实例必须指向同一个业务数据库。 |
| `XIAOBAI_DB_PORT` | `13307` | MySQL 端口；本地自建实例常用 3306，须显式匹配。 |
| `XIAOBAI_DB_NAME` | `xiaobai_ds` | 业务库名。 |
| `XIAOBAI_DB_USER` | 必填 | 业务数据库账号。 |
| `XIAOBAI_DB_PASSWORD` | 必填，保密 | 业务数据库密码。 |
| `MYSQL_USER`、`MYSQL_PASSWORD` | 可选兼容来源 | 从 mysql.env 加载时，未设 XIAOBAI_DB_USER/PASSWORD 才用这两个值补充；随后不向子进程保留 MYSQL_PASSWORD。 |
| `XIAOBAI_REDIS_URL` | 生产功能需配置 | 共用 Redis URL，支持 TCP 或 Unix socket；用于导演唤醒、事件通知、活动状态与鉴权缓存。Unix socket 仅适用于能访问同一 socket 的本机进程，多机应用使用可达的 Redis 地址。 |
| `XIAOBAI_REDIS_PREFIX` | `xiaobai:` | Redis 键和通知频道前缀；同一业务集群一致，不同独立环境使用不同前缀。 |

MySQL 是任务、事件和检查点引用的权威数据源；Redis 不保存唯一任务副本。Redis 不可用时轻量活动状态返回 503 并退避，运行中的 SSE 仍可按配置补查 MySQL。

## Milvus 素材检索

Milvus 是独立共享搜索服务，不是 API／Worker 伴生进程。MySQL 的 `material_item_versions`、`material_search_documents` 和 `material_release_changes` 是权威来源；两个相同配置的 `material-indexer` 竞争 MySQL 租约刷新索引。浏览器不直连 Milvus，精确版本执行也不依赖搜索索引。

| 参数 | 默认值／要求 | 含义 |
| --- | --- | --- |
| `XIAOBAI_MILVUS_URI` | `http://127.0.0.1:19530` | 公司 Milvus 集群或测试 Standalone 的统一客户端地址；所有同类型业务服务和 Indexer 配置相同。 |
| `XIAOBAI_MILVUS_DATABASE` | `default` | 已授权使用的 Milvus database。Indexer 只在其中创建版本化 collection 和 alias。 |
| `XIAOBAI_MILVUS_ALIAS` | `xiaobai_materials_current` | 业务查询固定使用的 alias；全量基准验证完成后原子切换，不在调用方保存物理 collection 名。 |
| `XIAOBAI_MILVUS_TOKEN_FILE` | `.data/milvus-token`；本地无认证可不存在 | 公司集群访问 token 文件，权限设为 0600；凭证不写 runtime.env、不提交。 |
| `XIAOBAI_MILVUS_CA_CERT` | 未设 | 使用企业 TLS 时的 CA 文件路径。 |
| `XIAOBAI_MILVUS_SERVER_NAME` | 未设 | 企业 TLS 证书要求独立 server name 时配置。 |

测试环境由 `updream-video-ds-milvus-local.service` 管理 Milvus 2.6.28 Standalone。它使用三个容器但只向 `127.0.0.1` 暴露 Milvus 端口；持久数据写入 `XIAOBAI_MILVUS_LOCAL_ROOT`，默认 `.data/milvus-standalone`。容器镜像层必须位于数据盘容器运行时，不得回退到系统分区。生产接公司集群时不启用此单元。

本地测试服务可配置：`XIAOBAI_DOCKER_BIN`（容器客户端绝对路径）、`XIAOBAI_MILVUS_IMAGE`、`XIAOBAI_MILVUS_ETCD_IMAGE`、`XIAOBAI_MILVUS_MINIO_IMAGE`、`XIAOBAI_MILVUS_LOCAL_ROOT`、`XIAOBAI_MILVUS_LOCAL_PORT` 和 `XIAOBAI_MILVUS_LOCAL_METRICS_PORT`。这些值对两个 Indexer 完全相同；`@1/@2` 只让 systemd 启动两个相同进程，应用不读取 `%i`，不产生实例配置。

## 宿主机导演

建议放在 `.data/dsh-worker.env`，所有导演实例相同。

| 参数 | 默认值／要求 | 含义 |
| --- | --- | --- |
| `DEEPSEEK_BASE_URL` | 共享模式必填 | 导演模型兼容接口的根地址；请求经过本机按会话路由的转发器，用于独立结束已提交后台任务的轮次。 |
| `DEEPSEEK_API_KEY` | 必填，保密 | 导演模型上游密钥；原生进程使用本机转发器短期密钥，不直接持有该上游密钥。 |
| `XIAOBAI_DSH_MODEL` | 必填 | 上线时固定的导演模型。所有 DSH Worker 与其中全部 Harness 使用同一个值，不支持用户或对话切换。 |
| `XIAOBAI_DSH_PROVIDER` | `deepseek-official` | SDK provider 路由名，必须由所用 profile 支持。 |
| `XIAOBAI_DSH_MAX_TOKENS` | 未设时由 SDK／上游决定 | 单次模型输出 token 上限，配置时使用正整数；不是集群总 token 预算。 |
| `XIAOBAI_DSH_TIMEOUT` | `240` 秒 | SDK 普通协议响应等待时间；不等于整轮对话最长执行时间，模型转发连接与读取还受 DSH_PROXY_* 控制。 |
| `DSH_CONTEXT_WINDOW` | `1000000` token | 原生 Harness 的上下文窗口参数；结合模型实际能力设置。 |

共享生命周期扩展严格依赖 `deepseek-harness-sdk==0.2.3a3` 和对应 runtime。升级版本必须先适配扩展并运行并发、取消、恢复和崩溃回归，不通过时 Worker 不领取任务。Harness 总数、对话并发和 Worker 部署数是三个独立的数值配置，见完整运行配置表。

V6 分镜子 Agent 由 DSH Worker 在原 turn 租约下调用，使用同一宿主模型全局请求账本；不是独立 Worker 或队列。以下配置在所有导演实例保持一致，凭证只在可信宿主 transport 中读取，纯编译 CLI 不接收凭证。

| 参数 | 默认值／要求 | 含义 |
| --- | --- | --- |
| `XIAOBAI_STORYBOARD_MODEL` | `hy4-flash` | 固定的分镜模型；创建后不能用修改配置的方式给同一分镜任务换模型。 |
| `XIAOBAI_STORYBOARD_ENDPOINT` | `https://llmapi.bilibili.co/v1/chat/completions` | HTTPS 完整接口地址，禁止在地址中携带凭证、查询参数或片段。 |
| `XIAOBAI_SCRIPT_WRITER_ENDPOINT` | `https://llmapi.bilibili.co/v1/chat/completions` | 编剧宿主 HTTPS 完整接口地址；与分镜采用相同的凭证加载、期限及单次请求约束，不开放给用户设置。 |
| `BILIBILI_LLM_GATEWAY_API_KEY` | 必填或使用下行私有文件 | 分镜模型与可信视觉工具使用的网关凭证，不传给主导演／子 Agent 的消息或用户脚本。 |
| `XIAOBAI_VISION_API_KEY_FILE` | `.data/vision-api-key`，0600 | 未设置上行环境变量时读取的私有凭证文件。 |

调用次数、输入／输出、累计保守 token、累计预留秒数与反问轮数见 [配置参考](CONFIGURATION.md)。这些是准入预算，不冒充上游实际用量或费用；未知请求不自动重发。发布验收必须包含真实网关能力及全局占位检查。

### TODOs 迁移的模型设置（实施中）

以下为新版本部署登记，完整迁移验收前不得单独切换线上。四个产品开关与资源预算
见数值配置；设置写入 SQL、提示词正文写入不可变对象。配置改变只影响新任务解析，
原任务继续按冻结的模型、Profile 版本及正文引用恢复。

图片和视频在内置能力与部署政策范围内，另须存在已验证、部署、准售和定价的直连规格。可售集为空时，默认值不赋予实际选择或发单权限。确认前若设置已变更，先刷新计划再绑定准确模型和价格。已受理原请求仍按原身份恢复。细节见[生成设置与选模](MEDIA_SELECTION.md)。

| 参数 | 默认值／要求 | 含义 |
| --- | --- | --- |
| `XIAOBAI_MODEL_SETTINGS_ADMIN_IDS` | 空，不授予全局写权限 | 明确管理员账号 ID，以逗号分隔；不使用素材馆默认管理员权限。所有 API 实例一致。 |
| `XIAOBAI_SCRIPT_WRITER_MODEL` | `hy4-flash` | 编剧部署默认模型。 |
| `XIAOBAI_VIDEO_ANALYSIS_MODEL` | 依次使用 `XIAOBAI_VIDEO_REVIEW_MODEL`、`XIAOBAI_VISION_MODEL`、`qwen3.8-flash` | 解析部署默认模型，必须通过对应视觉输入能力验证。 |
| `XIAOBAI_IMAGE_MODEL` | `seedream-5.0-pro` | 图片部署默认；不会自动扩展供应商已验证能力。 |
| `XIAOBAI_VIDEO_MODEL` | `paiwo-v7` | 视频策略默认。当前只记录探测证据，未开放报价。 |
| `XIAOBAI_SCRIPT_WRITER_ALLOWED_MODELS` / `XIAOBAI_STORYBOARD_ALLOWED_MODELS` / `XIAOBAI_VIDEO_ANALYSIS_ALLOWED_MODELS` / `XIAOBAI_IMAGE_ALLOWED_MODELS` / `XIAOBAI_VIDEO_ALLOWED_MODELS` | 对应角色的部署默认模型 | 运维先核验能力再登记的逗号分隔模型集合；无重复、必须包含部署默认。管理员仅能在此集合中维护全局允许清单和默认值；用户只能选择其子集。 |

模型名称不是地址，用户不能提交 endpoint、供应商凭证或对象引用。个人 Profile
归档不释放保留版本额度，也不删除原正文；读取原正文按协议最大 256 KiB 有界，
降低新建正文上限不会阻断已有正文恢复。传输名额按 API 部署实例数向下均分，
无空位立即 503，单进程最多 512 MiB 地址空间；没有等待线程队列。

## 对象存储和上传

建议放在 `.data/storage.env`，供 API、导演和媒体 Worker 读取。

| 参数 | 默认值／要求 | 含义 |
| --- | --- | --- |
| `XIAOBAI_S3_BUCKET` | 在线服务必填 | 会话附件、checkpoint、workspace 和任务产物的共享私有桶。仅直接调用 `ObjectStore` 的隔离单测允许回退 `XIAOBAI_DATA/objects`；API、DSH、生成／剪辑 Worker 缺少此项会拒绝启动。 |
| `XIAOBAI_S3_ENDPOINT` | boto3 默认解析 | 附件归档须显式设置兼容的 IPv4 原点，使用 path-style、SigV4 与固定凭证。禁止匿名访问。 |
| `XIAOBAI_S3_LOCAL_STORE_TOKEN` | 本机开发回环服务必填，保密 | [私有配置和轮换](LOCAL_STORE_AUTH.md)。仅限指定回环地址，独立随机 32 字节，编码为 64 个小写十六进制字符。 |
| `AWS_ACCESS_KEY_ID`、`AWS_SECRET_ACCESS_KEY` | 按存储要求，保密 | 常规 S3 客户端使用的 boto3 标准凭证。 |
| `AWS_SESSION_TOKEN` | 使用临时凭证时配置，保密 | 常规 S3 临时凭证的会话令牌。 |
| `XIAOBAI_BOS_BUCKET` | 未设 | 素材库及其导出的独立桶。启用时须核验匿名拒绝，其他 BOS 必填项必须齐全。配置后仍由[平台接收会话附件](ATTACHMENT_UPLOAD.md)。 |
| `XIAOBAI_BOS_ENDPOINT` | BOSS 启用时必填 | 服务端访问 BOSS 的 S3 兼容地址。 |
| `XIAOBAI_BOS_ACCESS_KEY_ID`、`XIAOBAI_BOS_SECRET_ACCESS_KEY` | BOSS 启用时必填，保密 | BOSS 访问凭证，不发送给浏览器。 |
| `XIAOBAI_BOS_PUBLIC_ENDPOINT` | `https://boss-shjd.biliapi.net` | 素材库导出签名下载使用的 HTTPS origin；不带路径、查询参数或用户信息。 |
| `XIAOBAI_BOS_REGION` | `updream` | BOSS 签名区域参数。 |
| `XIAOBAI_BOS_PREFIX` | 空 | BOSS 业务对象键前缀；按实际桶内命名约定设置。 |
| `XIAOBAI_TRANSFER_TRUSTED_HOSTS` | 空 | 逗号分隔的外部文件传输可信主机名单；仅为明确允许的私网来源设置，不影响账号鉴权。 |

## 生成、剪辑和沙箱模型

2026-12-15 沙箱模板升级：三个 Harness 均使用模板内置客户端。模板 ID、版本、迁移／回退及验证记录见 [沙箱模板升级](HARNESS_TEMPLATE_UPGRADE_20261215.md)。宿主导演同时升级并固定到 DeepSeek SDK/runtime 0.2.3a3。

建议使用 `.data/media-worker.env`、`.data/sandbox-agent.env` 及 model-gateway.env。统一 Media Worker 的所有实例加载同一份配置，图片、视频、编辑、检索分别设置集群预算并按 MEDIA_WORKER_COUNT 向下均分。迁移时合并原服务配置，冲突项显式审查；停用并禁用旧生成、编辑和检索单元，禁止新旧同时启动。

| 参数／参数族 | 默认值／要求 | 含义 |
| --- | --- | --- |
| `VIDEO_AGENT_EDIT_SANDBOX_TEMPLATE` | 必填 | 阿里云剪辑沙箱的基础模板 ID。 |
| `VIDEO_AGENT_EDIT_SANDBOX_API_KEY` | 必填，保密 | 沙箱控制面访问密钥。 |
| `VIDEO_AGENT_EDIT_SANDBOX_API_URL` | 必填 | 沙箱控制 API 地址。 |
| `VIDEO_AGENT_EDIT_SANDBOX_DOMAIN` | 必填 | 沙箱访问域名配置。 |
| `VIDEO_AGENT_EDIT_SANDBOX_DATA_DOMAIN` | 默认使用 DOMAIN | 沙箱数据面的访问域名，与控制面地址可不同。 |
| `XIAOBAI_SANDBOX_HARNESSES` | 空 | 向用户开放的后台 Harness，逗号分隔，只支持 deepseek、claude、codex；顺序决定默认选择；空表示不开放。 |
| `XIAOBAI_SANDBOX_MODEL_DEEPSEEK`、`..._CLAUDE`、`..._CODEX` | 对应角色启用时配置 | 各后台 Harness 使用的模型名称。 |
| `XIAOBAI_MEDIA_TEMPLATE_DEEPSEEK`、`..._CLAUDE`、`..._CODEX` | 可选，按部署模板配置 | 各 Harness 专属沙箱模板；应与已构建的运行环境一致。 |
| `XIAOBAI_GATEWAY_BIND` | 必填 | 模型网关监听地址，由 model-gateway/start 读取。 |
| `XIAOBAI_GATEWAY_PORT` | `29892` | 模型网关监听端口。 |
| `XIAOBAI_GATEWAY_LOCAL` | Agent 沙箱任务必填 | 沙箱实际可访问的内部网关根地址，不等同于监听地址。 |
| `XIAOBAI_GATEWAY_DEEPSEEK_UPSTREAM`、`..._CLAUDE_UPSTREAM`、`..._CODEX_UPSTREAM` | 对应角色启用时配置 | 各模型上游兼容接口根地址；未配置的路由返回 503。 |
| `XIAOBAI_GATEWAY_DEEPSEEK_KEY`、`..._CLAUDE_KEY`、`..._CODEX_KEY` | 对应角色启用时配置，保密 | 各模型上游凭证；不下发给远端任务，任务使用受预算限制的短期能力令牌。 |
| `BILIBILI_LLM_GATEWAY_API_KEY` | 图片识别需配置，保密 | 宿主机图片识别及可信视频验收 CLI 使用的网关密钥，导演私有环境需配置；视频 CLI 也可按下一行从私有文件读取。不传给用户脚本／远端沙箱。 |
| `XIAOBAI_VISION_API_KEY_FILE` | `.data/vision-api-key`，0600 | 媒体服务只在启动可信视频识别 CLI 时读取该文件，把密钥放入这次调用环境；不把它扩展给其他任务或用户脚本。已设置 BILIBILI_LLM_GATEWAY_API_KEY 时优先用环境值。文件不能提交到 Git。 |
| `XIAOBAI_VISION_HOST` | `llmapi.bilibili.co` | 图片识别网关主机名，不含协议或路径。 |
| `XIAOBAI_VISION_MODEL` | `qwen3.8-flash` | 图片／扫描文档识别模型名称，视频检查默认跟随此值。 |

| `XIAOBAI_VIDEO_REVIEW_MODEL` | 跟随 XIAOBAI_VISION_MODEL，默认 qwen3.8-flash | 视频画面检查模型；需要独立选择时覆盖，同类型 Worker 配置相同。 |
| `XIAOBAI_VIDEO_REVIEW_ENDPOINT` | https://VISION_HOST/v1/chat/completions | 视频识别的 HTTPS 请求地址；不允许 URL 内带账号、口令或查询参数。 |

图片识别总时限 VISION_TIMEOUT_SECONDS 默认 600 秒；视频识别 VIDEO_REVIEW_TIMEOUT_SECONDS 默认 120 秒。外层导演工具 DSH_TOOL_TIMEOUT_SECONDS 默认 720 秒，覆盖图片预处理与识别。VLM 已实测 qwen3.8-flash 的图片、文字及视频输入，支持流式推理和结果阶段；不查询外部排队。

`BILIBILI_LLM_GATEWAY_API_KEY` 配在导演私有环境；媒体服务优先使用已有环境值，否则只对视频调用读取私有密钥文件。视频 CLI 通过明确白名单接收识别所需凭据和调度租约，临时文件仅写本用户工作区，不能读取其他用户目录。视频通道失败会明确记录错误，并以“尚需看图复核”的结果回退，不伪装成视频已验收通过。

## 程序生成的上下文

导演工作记忆在每轮启动及每次模型请求前核对已提交的当前方案引用，仅变化时下载；
`XIAOBAI_DSH_WORKING_MEMORY_REFRESH_SECONDS` 默认 15 秒，小于代理总期限。
SQL 继续遵守原连接及读写超时，存储传输使用剩余刷新预算。各 DSH 实例配置一致，
不新增定时刷新线程；模型提交前失败关闭，具体恢复与查询成本见 [上下文迁移](SOURCE_TODOS_CONTEXT.md)。

`XIAOBAI_SERVICE` 只表示服务角色；`XIAOBAI_TRACE_ID`、`XIAOBAI_MEDIA_JOB_ID`、任务租约、`XIAOBAI_MEDIA_RECOVERY_ONLY`、EDIT_CONTEXT_JSON、EDIT_REPORT_JSON、EDIT_PROGRESS_JSON、EDIT_ARTIFACT_DIR、RUN_DIR、WORK_DIR、OUTPUT_PATH 等由服务或单个任务生成，不是运维手工调整的集群额度。`XIAOBAI_SCRIPT_ISSUES` 是任务问题回传数据。不要复制旧任务的 ID、租约或执行路径来配置新实例。

模板或渲染脚本还可读取工具专属参数（例如 RENDER_TEXT_BIN），其意义由对应模板定义；它们不改变 API、队列、Harness 或集群并发上限。

## 输出日志与托管 Redis

应用服务入口经 scripts/service_runner.py 转发输出，stdout/stderr 按服务角色写到共享的数据盘轮转文件，跨相同进程使用文件锁协调轮转；systemd 自身的启动／停止状态仍由 OS 管理。MainPID 是监督进程，实际服务 PID 见 `.data/runtime/<role>-<supervisor_pid>.json`。KillMode=mixed 先转发停止信号，超时才处理整个 cgroup，避免一开始就同时终止 Harness。

线上 Redis 是托管集群，不归本项目运维。本项目不修改服务器内存、淘汰策略、服务部署和 Redis 日志。XIAOBAI_REDIS_URL 指向统一业务入口；原生集群需 XIAOBAI_REDIS_CLUSTER_MODE=1 并确保节点地址可达，代理入口或本机测试服务用 0。SSE 配额存 MySQL 固定预留，无周期续期；Redis 只保存可丢失的缓存和通知数据。

项目 Python／pip／npm／模型缓存由 configure.sh 定向 XIAOBAI_DATA/cache，不改写用户 HOME。独立运行导入脚本、浏览器测试和下载器也应先加载 configure.sh，临时根目录使用数据盘。

素材库导出任务由现有统一媒体服务的独立线程／子进程处理，无需新增服务或凭证。API／媒体启动前必须完成 `scripts/migrate_material_exports.py` 加表迁移。两个实例使用相同 `CLUSTER_LIBRARY_EXPORT_SLOTS` 等配置并均分；导出不占剪辑、生成的业务名额。完整任务、资源、发布与回退说明见 [MATERIAL_EXPORTS.md](MATERIAL_EXPORTS.md)。
沙箱本地未知占位由 XIAOBAI_SANDBOX_UNKNOWN_RELEASE_SECONDS 控制（默认 3600）；所有 Media 实例使用相同值，实际原期限在 create 前持久化，至少覆盖请求 TTL 加供应商请求时限。外部查询/原环境清理复用 XIAOBAI_EXTERNAL_RECONCILE_REQUEST_SECONDS（默认 20）的总墙钟。新字段必须先停写迁移并通过启动门禁，详见 [沙箱未决恢复](SANDBOX_RECONCILIATION.md)。

模型网关 GATEWAY_INSTANCE_COUNT/GATEWAY_ENTRY_LIMIT/GATEWAY_INFLIGHT_LIMIT 与各 Harness 未知期限必须同类实例一致。Uvicorn 入口连接和 ASGI gate 同份额，SQL 总量不随扩容增加；详见[模型生命周期](MODEL_REQUEST_LIFECYCLE.md)。

素材导出两阶段交付要求 API 和全部媒体实例使用相同 storage.env 的 BOSS bucket/prefix/public endpoint；沿用已配置 BOSS 凭证，不写入示例或日志。新增转存参数和停写加表顺序见 [MATERIAL_EXPORT_DELIVERY.md](MATERIAL_EXPORT_DELIVERY.md)。
### 共享素材编码器

`LIBRARY_SEMANTIC_*` 控制 Indexer 的冻结词表、训练页、迭代、磁盘暂存、正文和总期限。
`LIBRARY_SEARCH_DOCUMENT_BYTES` 限制单个索引检索正文，`LIBRARY_SEARCH_PAYLOAD_BYTES` 限制一次查询正文总量；召回先取大小和身份，通过预算后才取正文。增量始终使用原 collection 的冻结编码器，环境词表/特征设置变化触发下一次候选构建，不原地改变旧向量含义。
默认 2048 词、64 行一页、3 次子空间迭代、1 GiB 暂存、8 MiB 编码器、300 秒训练。
LSA 使用固定 24 维源协议；API/DSH 不导入 numpy、不缓存全库文档或文档矩阵。
同类型服务配置相同，词表／算法变化通过新基线切换生效，不能原地更换旧索引编码器。
迁移及验证要求见 [共享检索](SOURCE_TODOS_SEARCH.md)。

DSH 和 Media 共用 STORYBOARD_REVISION_STATE_BYTES 控制新方案、修订和新生成累计正文预算，默认 8 MiB。降额前核查历史，原回收与历史读取硬上限 32 MiB。详见[直连方案写回](providers/direct-publication.md)。

### 可选远程素材向量

`XIAOBAI_LIBRARY_EMBEDDING_MAX_INPUTS=0` 默认关闭，不读取密钥。只有已批准向指定供应商
传送素材索引文本与搜索词并明确累计输入额度时才启用。不要复用导演或 Updream 的凭证。
所有实例共享相同配置，用受限权限的文件传递密钥。设定以下非数值项。

- `XIAOBAI_LIBRARY_EMBEDDING_URL` 为固定 HTTPS 地址，路径以 /embeddings 结尾，无用户信息、
  查询串或跳转。明文 HTTP 只允许回环地址供隔离测试。
- `XIAOBAI_LIBRARY_EMBEDDING_MODEL` 为供应商不可变版本。禁止使用自动换模型的别名。
- `XIAOBAI_LIBRARY_EMBEDDING_KEY_FILE` 为独立 Bearer 密钥文件的绝对路径，最多 8 KiB。

配置 `XIAOBAI_LIBRARY_EMBEDDING_DIMENSIONS` 为实际输出维数，默认 1024。
`XIAOBAI_LIBRARY_EMBEDDING_TIMEOUT_SECONDS` 默认 2 秒，单次查询另预留一半剩余时间供本地检索。
数值预算是输入条数，不能推算为货币金额。管理员可从 material_embedding_budget 的 global 行读取
charged，未知、失败和重复更换配置均不得抹掉已占用值。预算不足时仍可使用已确认的向量。
开启或切换前确认 Milvus 支持第五个向量字段并能同时容纳新旧集合，确认 SQL 日志和备份容量。
最大维数下每输入原始向量占 12 KiB，100 万输入仅向量约 11.45 GiB，索引和备份另算。
初次升级停写执行 `scripts/migrate_source_todos.py`，先启动 Indexer，待新基线、配置指纹和公共
位置全部核对通过再放行业务。停止远程能力时将预算设为 0 并重建本地基线，保留请求账本。
相关测试为 RM-TODOS-INDEX 系列，见[恢复矩阵](SOURCE_TODOS_SEARCH.md)。

## B 站内部搜索（统一 Media Worker，可选）

仅在公司包源安装锁定的底层 Discovery SDK，执行
`PIP_CONFIG_FILE=/dev/null .venv/bin/python -m pip install --no-deps --require-hashes -r requirements-bili-search.txt`。
两台实例共用权限 0600 的 `.data/media-worker.env`。下表前五项必须成组配置，全部未配置时保留独立部署的公网检索。凭证使用接入方获批的值，禁止写入仓库、参数、日志或客户端。

|配置|用途|
|---|---|
|XIAOBAI_BILI_SEARCH_ENV|只允许 pre，独立于宿主 DEPLOY_ENV|
|XIAOBAI_BILI_SEARCH_SERVICE|仅放行 search.router.router-main，通过 Discovery 解析，路径 /main/search|
|XIAOBAI_BILI_SEARCH_SOURCE|分配的 from_source，本次为 updream_search|
|XIAOBAI_BILI_SEARCH_APPKEY|搜索调用方标识|
|XIAOBAI_BILI_SEARCH_SECRET|对应签名密钥，仅由搜索适配器使用|
|XIAOBAI_BILI_SEARCH_TIMEOUT_SECONDS|默认 6，范围 2 至 15 秒，HTTP 预算扣除发现耗时|
|XIAOBAI_BILI_SEARCH_DETAIL_ENABLED|默认 1，当前环境显式设 0 关闭候选详情补查。修改后重启全部 Media Worker，直接链接和分析必需读取不受影响。|
|REGION、ZONE|宿主注入的机房区域和可用区，启用时必需|

上线前备份配置，核对所有实例继承的地域、SDK 和任务状态，重启两台 Media Worker。
上线后以同一配置运行 tests/test_bili_pre_search.py 的显式真机测试及 V4 discovery 流程，检查
reference.pre_search 的阶段与命中数。发现错误保留现场，禁止切换正式环境。恢复时停止新领取，
还原备份的代码和配置成对重启，核对健康与在途任务，禁止重放模型调用。

### 模型网关输入校准

| 变量 | 默认 | 含义 |
| --- | --- | --- |
| `XIAOBAI_GATEWAY_INPUT_CALIBRATION` | `shadow` | `off` 禁用，`shadow` 只观测，`apply` 仅对指定模型调整预留。 |
| `XIAOBAI_GATEWAY_CALIBRATED_ROUTES` | 空 | 逗号分隔的 harness/model 精确名称。空值不会启用调整。 |

适用于所有同类网关实例。发布、回退和验收见[模型请求生命周期](MODEL_REQUEST_LIFECYCLE.md)。

强杀恢复后核对服务 InvocationID、父子进程、原任务与供应商身份。监督脚本启动时按角色串行更新 PID 清单，仅回收本次启动同 PID 命名空间下已确认父子均退出的清单。历史无 scope 文件需核对来源并归档。作用于使用 service_runner.py 的服务下次启动，无数据库迁移。

### 直连候选路线对账配置

按[对账接入](providers/reconciliation.md)为每条版本化供应商和模型路线配置 MediaRoute.reconciliation。query_task、lookup_submission、lookup_charge 分别控制原任务查询、丢回执反查和原始账单读取，各自默认关闭。启用的能力必须有 evidence_id 和同版本的只读方法。所有同类实例使用相同路线快照。此配置属于服务端路线登记，不能由客户端、提示词或实例级环境覆盖。三条候选视频只支持按原任务号查询。两条图片同步返回。各路线均不支持缺回执反查或自动读取实际账单。独立成本核查见[账单导入](providers/direct-bills.md)。

## 直连候选的并发预算

[异步执行器](providers/async-execution.md#直连并发预算)把各项 CLUSTER_DIRECT_*_SLOTS 按 MEDIA_WORKER_COUNT 向下均分，余量保留。单实例 DNS 份额须覆盖 NETWORK。启用执行资源时每池、PROVIDER_INFLIGHT_LIMIT 和 CLUSTER_EXTERNAL_RECONCILE_SLOTS 至少每实例一个名额。新发步骤还受原分类领取、网络、全局在途及速率约束。等待网络不持有数据库事务或本地线程。禁止按排队人数预建协程。

## 图片和视频直连配置

进程启动时读取本机 DATA/config 私有快照。目录归运行身份且权限 0700，文件 0600 或 0400，单独备份和安装，禁止提交、传入子进程或沙箱。API 和导演加载 direct-catalog.json 和可选的 direct-offers.json，媒体 Worker 读取相同快照，另外加载 direct-runtime.json。前两份不含执行凭证。详见[部署和轮换](providers/direct-runtime.md)及[售价审批](providers/direct-offers.md)。

- 没有目录且没有报价和执行文件时，服务使用空可售集。只有目录、缺少售价或全 unpriced 时亦不产生售卖授权。配置已安装但内容非法、悬空绑定或版本冲突必须启动失败。媒体 Worker 有新发授权却无执行文件时拒绝启动。仍有直连原单时必须保留其完整执行资源。
- 当前四条保留配置均为 unpriced 且 active 关闭。第五条 PixVerse 缺结果域名证据，未安装。执行文件含端点、精确结果域名、凭证、可选 gateway_ipv4 和完整性绑定。内网供应商网关仅允许精确绑定 RFC1918 IPv4、所有 DNS 结果一致且原域名 TLS 验证通过。结果下载仍只准核实的公网地址。

直连私有归档仅使用默认共享 S3 桶，启动预检静态凭证、本地签名、数字 IPv4 端点和路径寻址。配置不得转发给外部模型。当前私有存储使用内网 HTTP，传输未加密，保护依赖内网隔离。变更端点前验证原桶、回读能力及 TLS 证书与地址匹配。禁止用公开上传桶替代。

按[直连并发预算](providers/async-execution.md#直连并发预算)统一更新 runtime.env 并重启。核对各进程配置及启动日志 media.direct.ready 中的 routes、active 和 direct_slots。active 仅代表目录开关数量，另以 API 和导演实际可售集及未授权拒绝验证售卖状态。缺原单绑定或需回退时先停新发，检查在途、原租约、冻结及账单，保留私有配置、归档与对账能力。禁止回退后将直连订单送往 CLI。

[直连参考图](providers/direct-reference.md)沿用已有默认存储、BOS 和集群分池，无新环境变量。核对 HTTP 私网范围、签名、真实 ETag 和回读摘要。所有 Media Worker 采用同一份配置。部署代码不改变模型的定价和启用状态。

## 直连报价和账户查询

参照[配置文件](providers/direct-offers.md)、[计划与恢复](providers/direct-director.md)、[积分查询](providers/credit-views.md)。全 unpriced 目录仅探测。正式条款在 API、导演、媒体三类服务同步加载，同类实例完全一致。未定价、停发或未授权的规格禁止发起直连。无新 DDL 和 Redis 键，核验原账本迁移及索引。先发布 API 和后台，再发布不可变前端并重渲染入口。回滚前暂停新发与核查冻结原单，禁止撤销仍需恢复的配置。

## 直连生成的方案写回

[交付写回](providers/direct-publication.md)复用 TRANSFER_SECONDS、MEDIA_COLLECTION_RETRIES、MEDIA_COLLECTION_RETRY_SECONDS 及现有网络、本地与数据库预算。无新增配置和迁移。按部署清单同步更新服务及不可变前端，验证工作区、审看与未同步提示。
