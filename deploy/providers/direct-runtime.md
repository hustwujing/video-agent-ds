# 直连 Worker 运行资源

遵照[媒体接入规范](../../docs/standards/13-media-providers.md)、[任务恢复矩阵](async-execution.md)和[单项执行](direct-worker.md)。[运行资源](../../shared/direct_runtime.py)仅注册经服务器核实的原路线。新发必须经过独立授权、用户确认、冻结、原任务和执行围栏。资源工厂不创建订单、不发起网络请求、不修改队列、数据库、Redis、积分或供应商额度。

## 设计和恢复矩阵

| 边界 | 约束与处理 |
| --- | --- |
| 启动或重启 | 执行文件缺失则无执行资源，若有新发授权须拒绝启动。拒绝目录或文件权限异常、重复和超限、未知字段、错版、密钥或端点错配、缺失共享存储。启动失败必须保持停用，禁止走默认账号或旧执行器。 |
| 新发前 | active 只限定可能新发的集合。精确路线另需可信授信、价格、审批、租约、冻结和准入检查，旧报价与新绑定不符时重新确认。 |
| 自有内网网关 | 仅由运维按原路线显式绑定单个已核验地址。每次按原域名解析，结果须全部与绑定地址一致，保留域名证书校验。错配拒绝连接，不直连备用地址。产物下载仍只允许公网。 |
| 提交和断线 | 只为当前一步构造单次异步 HTTPS，沿用原绝对期限。提交未知保留意图和占位，只查原身份。无按提交反查能力时不生成新请求。 |
| 接管、下架、取消或超时 | 保留原版本、原账号、原部署和凭证。下架只关新发，按原任务号查询已受理视频。无确证不推断取消或成本。到期结算及迟到事实分开处理。 |
| 下载、交付和恢复 | 仅使用原路线的精确结果域名、私有临时目录及默认共享对象存储。退出后重读原对象，下载失败不重提，只有有效交付可核销。 |
| 回滚 | 先停新发，保留全部未决绑定与密钥，整体恢复匹配的代码和配置。缺失原身份转人工核查，禁止改绑、切换备用供应商或调用旧 CLI。 |

## 路线与配置

目录和执行绑定两份私有 JSON 使用共享设置中的 DATA/config，目录 0700，文件 0600 或 0400，必须由进程身份持有。禁止符号链接、多硬链接、配置下发到浏览器、模型、Agent 子进程或沙箱。按服务身份分开安装，API 与导演只读取 direct-catalog.json 及可选的[正式售价](direct-offers.md)，无需 direct-runtime.json。每份文件均要求 version 为整数 1，routes 为 1 至 32 行的数组，含历史版本，单文件最多 256 KiB。拒绝重复字段、额外字段及重复路线版本。两个文件的顺序可以不同，版本集合必须一致。同类实例使用相同内容。

- direct-catalog.json 的每行字段为 route_id、version、upstream_id、account_scope、price_version、endpoint_ref 和布尔值 active。可选 provider 是可展示的公开标识，须匹配 [a-z][a-z0-9_-]{0,47}，不得填写账户、地址或秘密。缺省采用协议原供应商。相同协议的其他供应商仍须逐版本绑定部署、凭据、价格并独立验收。PixVerse 仅限原供应商。只允许已实现的协议、DS 模型、原上游模型或部署类型及[核实的能力](media-capabilities.md)。version 是不可复用的路线版本。account_scope 是稳定的原计费账号代号，账户或区域变化不能复用旧绑定。endpoint_ref 使用 endpoint_ref(root, allowed_hosts) 在受控配置流程生成，固定经过核实的完整 HTTPS 根地址和精确下载域名。只读报价进程无需知道真实端点、地址或密钥。目录中的部署标识和账号代号仅限服务端，严禁直接作为模型清单返回。
- direct-runtime.json 每行使用相同的 route_id 和 version，另含 root、allowed_hosts、secret 和 binding，可选 gateway_ipv4。使用 binding_digest(route, secret, gateway_ipv4=gateway) 生成 binding，gateway 取该行私有网关地址或 None。凭证、网关地址和路线任一变化都需要重新校验绑定。摘要只检测配置错配，不能证明账号归属或授权。禁止从客户端请求和结果 URL 反推配置。根地址要求小写域名和已确认的精确版本路径，无端口、尾斜线、用户信息或查询串。结果域名只用经核准的精确小写 DNS 名，拒绝通配、IP 和重复，最多 32 个。G1 只取内嵌 PNG，域名列表为空。
- gateway_ipv4 缺省或 JSON null 时，网关仅允许公网。自有内网网关必须另行核实归属、域名、地址、TLS 证书和应用权限，逐行写入一个 RFC 1918 标准点分十进制 IPv4 字符串。空串、CIDR、列表、带端口、主机名、回环、链路本地、公网或其他地址均拒绝。启动时只校验语法和绑定，不解析 DNS。实际提交和查询时按[原生 HTTPS 传输](../../shared/direct_media_http.py)校验 DNS 全部记录，只向匹配的数字地址连接并按原域名进行 TLS 校验。不得将网关地址传入下载或从结果 URL 自动批准地址。不得仅凭一次 DNS 解析授信。
- 配置审批需独立复查端点与账户权限、上游部署、结果域名、网关重试行为和价格。active 默认由发布方显式置 false，unpriced 不允许激活。同一 route_id 和 provider 组合最多一个版本 active，跨供应商版本也不能重名。见[会话切换](direct-provider-selection.md)。同账号密钥轮换须先核实原身份及原任务仍能访问，重新生成私有绑定。变更原身份、模型、价格、端点、内网网关地址或下载域名必须保留旧行并使用新版本。不可将未知请求转移到新版本。

| 路线 | 固定路径 | 已核验模型及本次私有准备 |
| --- | --- | --- |
| [openai-image](openai-image.md) | /v1 | G1 兼容网关，gpt-image-2，核对生成和编辑相同根路径 |
| [ark-image](ark.md) | /api/v3 | A1 seedream-5.0-pro，doubao-seedream-5-0-pro-260628，核对三份结果 |
| [ark-video](ark.md) | /api/v3 | A2 sed2，原私有部署号，回执模型 doubao-seedance-2-0-260128 |
| [happywan](happywan.md) | /api/v1 | H1 happywan 标准版，创建和查询同根 |
| [pixverse-v7](pixverse-v7.md) | /openapi/v2 | PVT1 paiwo-v7，v7。已核实官方国内根地址，现存原件和摘要缺结果域名证据，暂不配置 |

2026-12-22 最初在 Git 工作目录私有数据盘准备前四条，均为 v1、unpriced、禁止新发。三个已探测的根域名在本机均只解析到同一内网地址，四条路线均已单独绑定。未复制其他服务的配置文件，运行时不导入外部仓库、不读取旧账号、不调用 CLI。[候选价格版本](ai-tool-prices.md)保留原四条绑定，新增四条关闭的版本。生产配置须通过受控发布单独安装，不能随 Git 或通用前端发布复制。

## 启动校验和资源生命周期

先备份现有私有文件，检查历史直接请求及未结冻结，核对同类实例的权限、配置和可用版本。保持停发，按[部署清单](../../docs/checklists/deployment.md)在同一份代码及配置上完成预检。运行身份需配置平台统一 BOSS，禁止节点本地存储或公开附件桶。下面仅验证加载和构造，不能证明 TLS 连通、凭证可用或真实对象读写成功。仅输出数量，严禁打印对象、摘要、环境或配置内容。

```sh
.venv/bin/python -B - <<'PY'
from time import monotonic
from shared.direct_runtime import load_catalog, load_runtime
catalog = load_catalog()
runtime = load_runtime()
if catalog is None or runtime is None or catalog.routes != runtime.routes or runtime.active_refs:
    raise SystemExit('Missing, inconsistent or unexpectedly active configuration')
for route in runtime.routes.values():
    runtime.resources(route, deadline=monotonic() + 10)
print('retained', len(runtime.routes), 'active', len(runtime.active_refs))
PY
```

API 与导演在启动时执行 direct_channel.configure(load_catalog())。Worker 在事务及异步循环外调用 load_runtime()，使用运行资源或单独读取的目录调用相同的 configure。两种加载器各自文件缺失返回 None。无任何文件时目录为空，不接生成新单。有已受理直连订单时必须保留完整执行资源。既有文件若损坏必须中止启动，异常标注阶段、行序或受控类别，不应记录原文。Worker 还要求本机数据盘 DATA/direct-work 为进程所有的 0700 目录。加载一次，使用只读快照，配置切换须受控重载并保留原单可恢复版本。

默认 registry 不授权。受信任入口根据 active_refs 中的 RouteRef 核对逐条部署、实测、价格和当前权限证据，传入 access 元组或使用 runtime.with_access(access) 取得新快照。active_refs 本身不构成授信。[单步执行器](../../edit-worker/direct_generation.py)按以下形式接收原始完整路线。调用处仍需保证原身份、准入、冻结和过期决策。

```python
step = await advance(e, plan, authority=authority, finalize=finalize,
                     **runtime.resources(e.route, deadline=deadline))
```

每步获取新的 HTTPS 对象、原域名集合和相同单调时钟截止值。只读恢复使用原 [registry](../../shared/media_routes.py) 和 [reconciler](reconciliation.md)。不跨步骤共享提交追踪号。控制路径复用[异步传输](direct-adapters.md)、[结果下载](direct-outputs.md)、[私有归档](direct-archive.md)及现有服务级连接、DNS、在途名额、存储与执行池预算。配置不创建并发任务、连接轮询或额外重试。授信入口需单独核实跨实例准入和真实共享存储访问。

## 验证范围

运行 `PYTHONPATH=.:tests:edit-worker .venv/bin/python -B -m unittest test_direct_runtime test_direct_media_adapters test_direct_async_http check_media_routes test_direct_local`。53 项离线回归通过。[新增测试](../../tests/test_direct_runtime.py)覆盖五条协议、历史版本与授信分离、文件缺失及恶意输入、权限和共享存储要求、原始版本及截止检查、同路线不同版本的网关地址隔离、网关校验与摘要错配、真实 advance 到底层 HTTP 替身。数据库准备与写回、对象客户端和 HTTP 采用替身。四条私有绑定另在工作树使用合成存储配置和禁止连接的环境通过加载检查。

### 2026-12-22 工作树真机验证

仅用合成几何静物，按[原始案例](ark.md) A1-T2、A2-T1 各一条串行验证。初次预检因网关只解析到内网地址停止，两条均未提交。配置精确绑定后沿用原请求身份、参数与摘要，经 load_runtime、原生 HTTPS、DirectMediaAdapter 和 collect_output 执行。仅在本机记录过程和取回结果，不调用 CLI，不操作用户订单、线上库或对象存储。每条最多创建一次和下载一次，视频只查询原任务，最多 48 次。断连或受理不明即停止，不重发。

| 路线 | 受理和执行 | 取回与校验 |
| --- | --- | --- |
| ark-image | 一次 POST，HTTP 200，24.959 秒同步成功 | 25.229 秒完成，JPEG 960×960、107575 字节。画面含蓝方块及橙球 |
| ark-video | 一次 POST，HTTP 200，5.435 秒受理，同一任务 GET 29 次均 HTTP 200 | 240.557 秒完成，MP4 864×496、97 帧、4.041667 秒、无音轨、439828 字节。抽帧可见橙球向右运动，蓝方块静止 |

两条下载地址均匹配各自登记域名并通过公网检查。完整解码后另行在禁止网络的环境逐条比对请求身份、发送次数、原回执摘要、状态转换、产物摘要和 verify_output 结果。未验证其余两条网关的真实提交、本次供应商账单、跨实例和生产存储、积分及订单全链路或十万用户到达。路线仍禁止新发。

### 停发与启动核验

发布前在 API、导演和媒体进程使用同一套运行配置和目录。加载目录时，所有安装的图片、视频域分别核对 CLUSTER_IMAGE_GENERATION_POLL_SLOTS、CLUSTER_GENERATION_POLL_SLOTS。任何一项按 MEDIA_WORKER_COUNT 向下取整为零，或通用直连资源池无份额，必须停止启动并修正配置。未安装的域不占用此约束。租期须大于两倍心跳。PROVIDER_IMAGE_UNKNOWN_RELEASE_SECONDS 和 PROVIDER_VIDEO_UNKNOWN_RELEASE_SECONDS 均须大于 TRANSFER_SECONDS，且大于 EXTERNAL_RECONCILE_REQUEST_SECONDS 加十秒。

|调整|新单与恢复|
|---|---|
|域 ADMISSION_SLOTS 均分为零、域 CONCURRENCY 为零、域 INFLIGHT_LIMIT 或 REQUESTS_PER_MINUTE 为零|该域暂停新发，页面无可选项且禁止报价。不会切换其他供应商。已受理项保留原通道，排队项受冻结截止与清理约束|
|进程仅允许恢复|不展示新发权限，恢复沿用原绑定。不要手工将任务级环境复制到其他服务|
|续办或资源配置不足|拒绝启动，恢复上一次完整配置后重启，核对仍在途的原单、冻结和任务计数。禁止通过删目录绕过原单恢复|

部署时同时重启读取目录的三个角色。验证会话设置的模型和供应商候选、报价拒绝、同域已受理单的原任务查单与交付。恢复新发后仍需重读当前权限和重新校验有效报价。配置交叉校验只证明具备最低运行条件，压力和恢复结果另行验收。
