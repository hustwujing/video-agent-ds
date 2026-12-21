# 错误传递发布检查

按异常来源抽查调用方、任务记录和用户提示。以异常处理器扫描定位宽泛捕获、转抛和空返回，逐项检查是否有更具体的上游证据。扫描目录包括 api、shared、两个 Worker、model-gateway 和 experiments/video-agent/core。静态命中数不能作为测试通过数。

|路径|故障注入和断言|用例模块|
|---|---|---|
|编剧、分镜|已完成但产物不合法，保留原回执并阻止重发|check_scriptwriter_tools、check_v6_storyboard_tools|
|检索和识别|HTTP 200 内含错误、截断、策略拦截、缺输出均不得按成功处理|test_vision_stream|
|检索台账、分段视频|区分未确认、已返回但保存异常和分段合并失败，检查原请求调用次数|test_failure_propagation、check_v4_discovery_models|
|CLI、MCP|损坏信封、字段缺失、重复工具请求、伪造任务身份，核对安全原因和父任务编号|test_failure_propagation、test_sandbox_recovery|
|剧本、模板、媒体|分页损坏、附件读取与上传失败，检查用户提示与内部定位信息隔离|check_writer_pages、test_template_original、test_interaction_media_upload|
|生成、沙箱|明确拒绝和未确认分别处理，恢复不得重复付费|test_generation_receipts、test_sandbox_failure_semantics|

发布前在隔离库运行数据库用例和十万到达测试。检查活跃任务、租约、未决请求、版本和 Nginx，备份配置及变更文件。无需改表或新增配置。更新导演和媒体 Worker，滚动 API。复核服务、版本、健康及新增失败。排查 discovery.request_failed 和 discovery.receipt_unconfirmed 时按 job_id、request_key 关联，不输出请求正文。回滚恢复备份代码并重复服务检查，保留任务、回执和对账记录。

历史裸 ValueError 仍可能表达参数校验，新增模型和存储边界必须在来源处生成结构化错误。隔离测试不能证明所有供应商线上返回格式。

## 检索与参数纠错补充检查

同步更新导演、媒体 Worker 及其 CLI。无新增配置、数据库访问或外部调用。新校验仅遍历已有字节上限内的回执，不另存正文。回滚时恢复相同版本的 shared 和导演工具，保留原台账。用 test_vision_stream 验证空来源、错误嵌套、拒答和 HTTP 状态，用 test_failure_propagation 验证恢复不重发，用 test_sandbox_recovery 验证重复输入保留首次原因及纠错次数上限。

## 回执终态和流式中断

同步部署 shared 到导演和媒体 Worker，核对检索、识别及审片的错误提示。无 SQL、配置或队列迁移。test_vision_stream 覆盖子任务失败、部分消息、两种响应模式拒答、错误结束和断流。check_v6_video_review_requests 使用隔离 HTTPS 和数据库验证错误结束时一次请求、无部分结果入库、重复读取保留原原因。未知终态继续对账，回滚代码不得删除回执或重发。校验复用原有界遍历、查询结果与响应预算。

生成终态新增 TASK_SERVICE_UNAVAILABLE，沿用 provider_task_failed、accepted 和禁止重发。同步更新媒体 Worker 与对账调用者。使用隔离 check_external_reconciliation 和 check_provider_deletion 验证原任务身份、终态落库、重读及名额。无需改表，旧版本遇到新码可能显示未分类，回退保留原记录。

历史图片与视频通过 active_task_id 回收时，随媒体 Worker 更新生成 CLI。用 test_generation_recovery 验证取消、服务不可用及内部错误各只查询一次，不新增供应商请求。回滚保留原任务编号。

## 浏览器提交回执

消息、交互、素材馆与导出共用 backend.js 的错误解析，素材馆必须先加载该脚本。用 check_submission_errors.cjs、check_waiting_client.cjs、check_material_exports_client.cjs、check_live_client.cjs 验证真实等待保留原编号、故障不自动提交、无效回执保留草稿、刷新不重发及追踪编号回退。使用隔离 Chromium 和本地静态服务。无需改表或重启业务服务。备份 runtime.env 和入口配置，用 publish_frontend.py 创建新目录，更新 XIAOBAI_INGRESS_FRONTEND_ROOT，render_ingress.py 渲染后检查并重载 Nginx。核对 HTML、脚本哈希及响应头。回滚切回旧目录与原入口配置，检查重载，保留本地草稿及服务器任务。

### 审批、设置及文件上传
发布前运行 check_submission_errors、check_agent_settings_client 和 check_attachment_upload，检查无效回执、查询拒绝、版本冲突及直传错误。用 test_material_cache_startup 验证并发首次打开，十万到达验收检查 API 素材访问和完整过程日志。共享缓存仅改变进程内就绪判定，API、导演及媒体进程在空闲时重载，无 SQL、Redis、业务租约或配置变更。前端发布新目录，核对 Nginx，回退时恢复上一入口、代码和配置并在空闲时重启涉及进程。

### 删除、审批、取消与素材入库
只发布前端不可变目录。核对 check_submission_errors、check_overload_client、check_library_upload_wait、check_material_delete，确认错误审批不能覆盖草稿，未确认入库不能触发自动重发。检查 Nginx 实际返回的资源、CSP 与缓存头。无数据库、Redis、租约、配额或 API 协议调整，回退时恢复原入口目录及配置后检查并重载 Nginx。

### 回执清单与前端消费

在项目虚拟环境运行 `PYTHONPATH=.:tests python -m unittest test_api_receipts`。以 127.0.0.1 静态服务提供待发前端，将 TEST_BASE 指向其根目录，配置 Playwright 和 CHROME_PATH 后运行 `node tests/check_api_receipts.cjs`。检查创建与复制、导入、链接上传、导出取消与下载的异常分支，确认没有重放、错改任务或错误导航。清单匹配不能替代行为测试。

本次仅切换不可变前端目录。发布后核对入口和脚本摘要、健康与准入，再对发布目录隔离复测。回退时恢复备份的入口配置及旧目录引用，执行 nginx -t 后重载并复核。无需迁移数据或重启 Worker。

### 沙箱命令

核对 [命令清单](../docs/ERROR_CONTRACTS.md) 和 test_command_contracts。隔离数据库运行 check_sandbox_create，核验 SDK 单次 RPC、命令拒绝分类、准备退出码及超时保留原身份。只更新 Media Worker，父进程和按路径启动的命令子进程需同步切换。确认媒体任务和清理已排空后停止全部媒体实例，备份并同步文件，再恢复所有媒体实例，核对进程、配置、队列和健康。回退时同样停媒体实例，恢复原文件并复核。无数据库或前端变更。

同批同步 sandbox-runtime/runner.py，由 Media Worker 为新沙箱下发。运行 test_v6_sandbox_tool_events，验证工具证据损坏显示 unknown，正常半行等待写完。排障按原任务与修订查看 sandbox.event_gap 的 stream 和 reason。无需重新运行历史任务。

### 供应商提交与对账

核对 [供应商清单](../docs/ERROR_CONTRACTS.md)。执行 test_provider_error_contracts、test_v6_generation_wire_observation 和隔离 MySQL 的 check_provider_outcomes、check_external_reconciliation 相关用例。核对同码拒绝与已受理失败、错配取消和超时释放。CLI 使用本机测试服务，禁止拿付费请求验证重放。

本批修改的共享生成分类、进度、对账及生成 CLI 路径由统一 Media Worker 和其子进程消费。API 与导演继续读取原有结果字段，未改 SQL、配置、入口或索引。排空媒体在途后备份并同步共享文件与 CLI，恢复所有媒体实例，核对实际配置、任务、供应商与健康。回退需同时还原两部分代码，保留原账本。

### Media Worker 发布错误

本批仅更新统一 Media Worker。排空媒体与清理后备份、同步并恢复全部同类型实例，核对配置一致、服务健康及在途记录。回退同步恢复 main.py 和 result_payload.py。无数据库或前端迁移。使用 test_generation_worker_resume、test_sandbox_failure_semantics 注入连续失败、失租和旧修订，使用隔离 MySQL 的 check_media_workspace 核验冲突、取消和回滚。按 job_id 查看 job.publication_failed 和最终任务的 error、publication_error。

## 导演会话、追加与上下文恢复

按[导演错误清单](../docs/ERROR_CONTRACTS.md#导演-worker)核对原生投递身份、丢回执、进程退出、取消、上下文与模型未决。仅改导演 Worker 错误分支，无表、配置、前端或配额调整，无新增远程调用、查询、轮询或重放。运行清单所列隔离测试和 run_ultimate_100k.py。原生测试使用本地模型替身。

发布前查活动租约相关任务、供应商和清理，备份配置和旧文件，检查 Nginx。空闲后停三台导演实例，再次核查，发布同一提交并启动。核对实际 PID、同角色配置、健康、在途与部署目录隔离回归。失败时停导演、还原备份、启动并重查。不得重新提交原用户消息验证。

## 编剧与分镜子 Agent

[调用与恢复矩阵](../docs/ERROR_CONTRACTS.md#编剧和分镜子-agent)覆盖两类导演内子步骤。共享传输模块仅由这两条运行路径调用。无新增服务、SQL、配置、远程调用或重试，不改变父租约、同角色容量、账本到期或进程回收。跑隔离生命周期、原 CLI 工具、流式连接、存储和十万到达测试。模型使用受控替身。

按导演发布流程备份配置与代码，查在途、清理和 schema，检查 Nginx，空闲时停三个导演实例并二次核对，同步提交后启动。复核实例配置一致性、健康、任务及部署目录专项测试。故障时停止导演恢复备份并再次验收。发现 settlement_failed 应按原模型请求核查是否落库，禁止补发模型调用。

## MCP 工具桥接

[桥接矩阵](../docs/ERROR_CONTRACTS.md#mcp-工具桥接)覆盖 Python 宿主、原生 DS 扩展和 stdio。无新增 SQL、远程调用、配置或重试，单包 2 MiB。运行 node tests/check_mcp_wire.mjs、Python 套接字、原生会话及隔离十万到达测试。正常模型流量由本地替身代替。

按导演发布流程核查任务、备份、检查 Nginx，空闲后停三个导演实例，二次核查并同步整个提交，重新启动以加载扩展。验证实际配置、健康、在途、部署目录套接字测试。回退须同时恢复 Python 和扩展并重启导演。客户端丢失回执时按原任务查证，禁止重放付费操作。

### 第八批素材搜索

API 与导演读取路径增加有界回执校验。没有新增查询、重试、表、配置、索引发布或前端资源变更。验证 test_material_search_receipts、test_catalog_api、test_api_receipts、check_api_receipts.cjs 和素材架构检查。备份后排空导演，按兼容发布流程轮换 API 子进程，核对同角色配置、入口健康与当前索引的只读搜索及浏览。失败恢复原文件并重新轮换 API、恢复导演。无需重建索引。

### 第九批调度与租约

影响导演和统一媒体 Worker。SQL、配置、租约间隔、分桶、执行池及 API 不变。发布前验证 test_lease_diagnostics、隔离 MySQL 队列、统一媒体隔离和十万到达准入。检查在途并备份，排空两类 Worker 后同步，同角色配置须一致。恢复后核对进程、入口、在途与租约日志。回退时停两类 Worker 并恢复原文件，移除本次新增且旧版本不存在的模块后启动。

lease.renew_failed 可按资源与数据库原码定位。lease.renew_recovered 表示续租事务已恢复。lease.renew_stopped 的 not_renewed 只表示更新未命中，需结合终态与当前持有者判断。projection_mismatch 需检查投影，allocation_deadline 需检查沙箱分配期限。scheduler.execution_failed 不证明远端调用失败，按原请求身份对账。

### 第十批基础设施错误隔离

共享数据库、Redis 通知、对象流、进程与 HTTP 超时涉及 API、导演、媒体、索引和网关。无新增 SQL、表、配置、Redis 键、重试或前端变更。运行 test_infrastructure_errors、隔离队列与优先级故障、进程组、回环 HTTP 和容量恢复检查。HTTP 成功夹具使用非空模型输出。

核对六类在途和配置备份，停后台应用实例，按原配置恢复，兼容轮换 API。核对每类配置、入口和网关健康、索引只读检索及 SQL 事务。回退恢复备份文件并重新启动相关进程和轮换 API。infrastructure.operation_failed 结合 error_phase、suppressed 与异常链排查。priority.cache_update_failed 保留旧事件名。sql_close_after_commit 代表提交已确认，不手动重发。

### 跨层复审与素材馆前端

仅素材馆静态资源改变。发布前运行 check_cross_layer_failures.cjs、check_api_receipts.cjs、check_library_upload_wait.cjs、check_submission_errors.cjs 和隔离 check_provider_outcomes.py。跨层脚本使用项目 Python、Playwright 和仅回环 TEST_BASE，所有 API 请求由夹具接管。通过 publish_frontend.py 新建不可变目录后切换入口，检查 Nginx、页面缓存策略、CSP 与实际脚本字节，复跑浏览器验证。回退恢复旧入口根目录和配置，检查后重载，无需服务重启或迁移。

### 场景 S12、S13、S15

执行 test_scenario_error_contracts、test_api_receipts 和 check_cross_layer_failures.cjs。检查取消附带异常、双错去重、审批后的导演失败和已处理审批回放。仅静态展示，无表、服务配置、请求或重试变更。核对在途任务，备份配置后发布新不可变目录，检查并重载 Nginx，比较入口与脚本并复跑拦截 API 的浏览器测试。回退恢复旧 root 和配置片段，检查重载，再核对原任务。

### S01 至 S05

发布前运行场景清单中的隔离用例及 API 契约检查。仅更新浏览器错误展示和重试入口，不涉及数据库迁移或后端重启。备份配置并发布不可变目录，检查和重载 Nginx，核对三页共用的 backend.js 版本和 studio.js。回环拦截 API 复验上传、消息、登录和轮次错误。异常时切回旧目录与 Nginx 片段并复核服务及在途任务。

### S06 至 S10

静态卡片更新，无迁移、后端请求或准入变更。运行场景清单的隔离验证，下载测试使用 run_v6_browser_contracts.py delivery_links 提供真实回环下载响应。备份配置、检查任务后发布新不可变目录，检查并重载 Nginx，核对工作台、素材馆入口和脚本，拦截 API 复验部分结果与双重错误。回退恢复上一目录和配置片段，重新检查、加载并核对健康。

### S11 至 S15

仅变更工作台和交互脚本，无迁移、后端重启或额外查询。执行场景清单隔离测试，核对在途及备份后发布新不可变目录，检查并重载 Nginx。比对入口、studio.js 与 interactions.js，使用拦截 API 的浏览器验证试听、交互超时、取消和预览恢复。回退恢复原目录及 Nginx 片段，重新检查、加载并确认健康。

### 历史和实时游标恢复

仅更新静态脚本，无迁移和后端重启。运行场景清单第二轮及十万到达检查。核对在途、备份配置、发布新不可变目录，检查并重载 Nginx，比对三个入口及 backend.js、studio.js。拦截 API 复验实时重连、历史审批、刷新竞争。失败时切回旧目录与 Nginx 片段，重新检查、加载、核对健康和原任务。
