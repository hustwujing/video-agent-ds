# 跨服务错误传递清单

[HTTP 回执](API_RECEIPTS.md)单独登记。首批覆盖统一 Media Worker 向云沙箱发送的命令。后续分批审计沙箱事件及产物、供应商、媒体调度、导演、子 Agent、MCP、模型网关、素材、分布式队列与基础设施。未登记项仍待核验。

## 沙箱命令

| 步骤 | 调用位置 | 用户可见步骤 |
|---|---|---|
| network | agent_job.restrict_gateway | 网络配置 |
| capabilities | aliyun.stage_runner | 运行环境探测 |
| dependencies | agent_job.stage_runtime | 媒体依赖检查 |
| harness | agent_job.stage_runtime | Agent 环境检查 |
| unpack | agent_job.stage_runtime | Agent 安装包解压 |
| launch | agent_job.run | Agent 启动 |

SDK 子进程只传分类及可选数字退出码。父进程按固定步骤生成 OperationError，sandbox_step 保留原错误。edit-worker/main.py 在原租约下调用 media.finish，结果包含 message 和 error.public()，供任务查询及事件消费。取消、失租优先。日志按 job_id 和 command_step 定位，不记录命令、凭证或原始输出。

| SDK 证据 | 错误码 | 处置 |
|---|---|---|
| RateLimitException | sandbox_command_resource_exhausted | 提示限流或额度已满 |
| AuthenticationException | sandbox_command_unauthenticated | 提示鉴权失败 |
| InvalidArgumentException | sandbox_command_invalid_argument | 提示沙箱拒绝命令参数 |
| CommandExitException | sandbox_command_exit | 前台准备失败，展示具体步骤和退出码 |
| 启动超时、断连、缺失或无效回执 | sandbox_launch_unconfirmed | unknown，按原 execution 和 revision 观察，远端启动目录防重 |
| 前台命令超时或断连 | 原步骤异常 | 沿用准备期限和原任务观察预算 |

前四种不自动重发。命令失败不证明实例已删除，分配名额仍走原清理及到期对账。原任务未知不允许重新创建。验证见 test_command_contracts 和 check_sandbox_create，后者使用隔离 MySQL、本地 RPC 与真实 SDK 子进程。

## 沙箱事件

runner.read_events 分流读取 activity（工具活动）、issue（脚本诊断）和 report（主动汇报）。各流仅保留首个异常分类，终态 event_gaps 由宿主核对 execution_id 和 revision 后按白名单记录 sandbox.event_gap。日志不含事件正文。活动丢失使工具证据汇总为 unknown，不能认定过程完整。诊断或汇报丢失不改写真实交付结果，不触发重试。

完整坏行记 invalid，半行等待写完，最终仍不完整记 truncated。超长或超过总量记 oversized，写入端报告缺口记 writer_gap，日志已满记 journal_full，已读文件消失记 missing，读写异常记 io。验证见 test_v6_sandbox_tool_events。

## 直连生成与原请求对账

只接收平台审批绑定的订单。失去租约不代表请求没有发出。未取得有效回执时保留原请求状态和追踪证据，禁止按任务名、时间或相近金额匹配。交付、积分、执行、实际费用分别核对。见[签名账单核验](../deploy/providers/direct-bills.md)。

## Media Worker 执行与发布

| 边界 | 证据与用户错误 | 恢复 |
|---|---|---|
| execute_pinned_job 收到空对象或非对象 | invalid_media_result，结果未确认 | 禁止以空回执宣告完成 |
| 保存工作区 | 文件变更、符号链接、文件或变更数超限按发布错误分类 | 保留原任务和工作区，不引导用户修改输入参数 |
| 归档交付物 | 缺文件标为 media_output_missing，拒绝访问和存储写入失败保留具体分类 | 已成功执行的沙箱仅在预算内回收原产物 |
| 执行失败后再次发生发布异常 | result.error 保留原始失败，publication_error 记录后续异常，日志 job.publication_failed 带步骤和错误码 | 保留原副作用状态与缺失项，不能因归档故障重做任务 |
| 生成账本有在途请求 | 原单接管，按已知阶段展示，不能将开始发送显示为已受理 | 不开新路由 |
| 提交终态 | media.finish 事务中校验租约和沙箱修订 | 失租停止写入，旧修订转 revision_pending，继续原任务 |

验证见 test_generation_worker_resume、test_sandbox_failure_semantics、test_workspace_snapshot_bounds 和 check_media_workspace。发布错误使用固定文案，不回显文件路径。

## 导演 Worker

| 边界 | 证据与用户错误 | 恢复 |
|---|---|---|
| 追加消息 | accepted 必须同 ID，closed 允许缺省 ID。显式冲突、缺失确认身份、非法状态、空回执和传输异常分别记录 reason | 仅确认未接收可退队，其余 director_append_unknown 禁止重放 |
| 会话通知 | 缓冲异常 director_notification_buffer_failed，其他传输中断 director_session_interrupted，结构化错误原样传递 | 取消和失租走控制路径，未知结果先核对原请求 |
| 上下文恢复 | director_context_invalid、director_context_missing、director_context_timeout，已有业务错误优先 | 不加载旧缓存，不要求用户重新上传 |
| 原生结束 | 缺失或无效结束原因 director_terminal_invalid，明确失败保留 director.native_failure | 后续成功不能覆盖前序异常 |
| 模型账本 | 原 lease 有未决请求时 director_model_outcome_unknown，追加也未确认时保留两项提示 | 不重复发起模型调用 |
| 异常收尾 | director.session.stop_failed 单独记录关闭异常 | 原失败或取消按租约落库，最终 close 负责隔离未确认会话 |

回归见 test_director_session_errors、check_director_inbox_flow、check_director_inbox_native、check_director_model_lifecycle、check_working_memory_restore 和 check_director_failure_evidence。

## 编剧和分镜子 Agent

两个角色在导演父租约下复用原子操作、模型请求账本及对象存储。每次模型步骤最多一次 POST，本地编剧编辑没有模型副作用。

| 边界 | 证据与错误 | 恢复 |
|---|---|---|
| 远端非 200 | 明确拒绝如 429 保留 HTTP 状态和 none，503 等无法确认受理的结果为 unknown | 身份记录或结算异常单记 identity_record_failed、settlement_failed，保留原错误，原账本未结算仍需对账 |
| JSON 和 SSE | 结束后 message 缺失、正文为空、结束帧内容非法均报角色对应的 output_incomplete 和具体缺口 | completed，禁止重发。无有效结束证据仍为 unknown |
| 完整回执后账本更新失败 | settlement_failed，原请求号和已完成事实保留 | 不宣称已保存正文或发布成功，不发起第二次调用 |
| 原响应恢复 | 校验 task_id、revision 和 model_request_id，缺失或冲突报 response_identity_mismatch | 停在 apply 前，不重新请求 |
| 结果发布与展示 | publication 保存原失败，迟到回执写入故障另记 result_receipt_failed。presentation 表示发布后展示失败 | 展示错误不再写一遍结果。取消及失租保持控制分支 |
| 幂等读取与已有结果回收 | 核对任务及修订，编剧另核对存在的稿件版本。结果错误附原任务编号和修订 | 只查询原任务，保留模型 completed 或本地 none，不回显对象正文 |

验证见 test_child_error_contract、test_child_stream_socket、test_v6_storyboard_transport、test_v6_storyboard_storage、check_scriptwriter_lifecycle、check_v6_storyboard_lifecycle、check_scriptwriter_tools 和 check_v6_storyboard_tools。

## MCP 工具桥接

| 边界 | 错误证据 | 恢复 |
|---|---|---|
| 路由 | 会话不存在、已结束、消息上下文无效和租约过期分别报告 routing 原因 | 未执行工具，不能借用另一会话 |
| Python 工具执行 | 结构化失败保留原错误。可能写入的工具执行超时为 tool_timeout_unknown | 在原输入共享的 unsafe_tools 保留未知结果阻断，沿用原查询例外 |
| 工具结果 | 空值、无效 JSON、缺失读文件元数据和编码后超限分别检查。按含转义和换行的完整包计 2 MiB | 先编码再记录执行成功。只读工具保留 none，可能已写入按 unknown 核查 |
| 原生 DS 和 stdio | 核对 JSON-RPC 版本、编号和工具内容。原生 DS 合并字节后严格解码 UTF-8 | 连接前失败 none，发送开始后的超时、断流、错号、非法内容 unknown。桥接不重发 |
| 实际交付 | mcp.end 的 completed 表示宿主已生成有效回执 | 不代表客户端已读。网络故障以接收端结果为准 |

验证见 test_mcp_wire、check_mcp_wire.mjs、test_mcp_call_identity、check_director_inbox_native、check_director_inbox_flow 和 check_runtime_streams。

## 沙箱模型网关

| 边界 | 证据与错误 | 结算与恢复 |
|---|---|---|
| 非成功 HTTP 响应 | 已有 429 等明确拒绝优先于供应商请求号保存异常，另记 sandbox.model_identity_failed | 按原 request_id 结算，明确拒绝与结果未知保持分离 |
| JSON 和 SSE | failed、incomplete、cancelled 终态分别记录 model_response_failed、model_response_incomplete、model_response_cancelled | completed 表示外部请求已结束，业务失败由 error_code 区分。返回原响应，按可信用量结算 |
| 缺少终态 | 流错误记录 model_stream_error，in_progress 即使带 usage 也不能完成 | unknown 保留原预留，禁止重放 |
| 用量异常 | 拒绝负值、布尔、超界和冲突的缓存计数，记录 sandbox.model_usage_unconfirmed | 终态保留，actual_tokens 为空，原预算不退，不写校准样本 |
| 清理与结算 | 关闭上游、客户端分别受限，失败记录 sandbox.model_close_failed。账本未确认与结算后下游交付失败分别报告 | 保持总清理期限及单次结算，不因校准或诊断异常丢失已结算回执 |

验证见 test_gateway_error_contract、test_model_calibration、test_error_boundary_diagnostics、check_gateway_transport、check_gateway_lifecycle 和 test_sandbox_security。

## 第八批 · 素材检索与交付

| 边界 | 错误处理与验证 |
|---|---|
| Milvus 单查询 → 素材馆、Studio、导演 catalog_search | 合法空列表允许零命中。缺失、错形、多组、超窗及物理键与版本不符在 SQL 前报 material_search_receipt_invalid。合法旧版本继续由 SQL 过滤。test_material_search_receipts |
| 详情回填 → 排序及展示 | 精确核对键集合、数量、正文类型、字节和摘要。失败中止整页，禁止拿错版本或改搜全库。test_catalog_api |
| 上传、预览、下载和对象读取 | 沿用 API 回执清单与 storage_read 校验，拒绝、找不到、损坏及导出失败分别保留。test_api_receipts、test_material_exports、check_api_receipts.cjs |
| 同步与建索引 | 检索依赖异常保留原因链，后台清理错误独立报告，不推进失败构建。test_material_sync_diagnostics、test_material_indexer_housekeeping |

## 第九批 · 分布式调度

| 边界 | 原因与隔离 | 验证 |
|---|---|---|
| 导演和媒体续租 | 事务异常保留错误链、数据库码与连续次数，提交成功才记录恢复。未续上、分配到期、队列投影不匹配分开。不得凭日志判定取消 | test_lease_diagnostics、check_director_claim、check_media_claim |
| 导演交互过期扫描、领取与派发 | director.scheduler_failed 按阶段区分。已结束执行的异常独立收集，不能误称队列不可用 | test_lease_diagnostics、check_shared_runtime |
| 媒体分池调度、沙箱清理与外部对账 | scheduler.execution_failed 区分执行类别与后台任务。领取或派发异常仍沿用类别退避。丢失执行结果不重发付费请求 | check_unified_media_worker、test_sandbox_recovery |

## 第十批 · 基础设施

| 边界 | 处理 | 回归 |
|---|---|---|
| MySQL 游标、回滚和连接退出 | 原异常优先，提交抛错不推断成功，不执行通知。确认提交后独立记录关闭错误 | test_infrastructure_errors、run_mysql_queue_checks |
| Redis 优先级、导演、媒体、事件 | 提交后各通道独立，异常不改变受理，无自动重提。读取异常按普通级别且不查库 | check_priority_dispatch、test_infrastructure_errors |
| 对象流 | 读取及完整性错误优先，关闭失败另记，单独关闭失败沿用存储错误处理 | test_infrastructure_errors |
| HTTP 总期限与进程组 | 超时保留底层异常链，终止失败仍尝试强制回收。不得重放原外部调用 | check_external_http_deadlines、test_process_stream |

## 跨模块反向复审 · 用户可见故障

[后端夹具](../tests/browser_failure_fixtures.py)调用供应商回执处理、原身份恢复、媒体事件发布及素材 API。SQL 和外部执行器隔离。由 [Chromium 检查](../tests/check_cross_layer_failures.cjs) 消费生成结果，核对刷新后的卡片原文、指导、排查编号、上传记录编号、请求计数和迟到错误。覆盖队列满、无法确认受理、已受理后审核拒绝、检索回执缺失、旧错误迟到、页面字段缺失和上传结果未知。另用 check_provider_outcomes.py 验证隔离 SQL 与本地 CLI 的调用及恢复证据。浏览器夹具不代表外部服务可用性或实际扣费。

业务场景按[用户场景错误审计](SCENARIO_ERROR_CONTRACTS.md)核对，接口或内部单点通过不代表整条链路通过。

编剧整稿改时长与逐句润色混用，在入场前返回 scriptwriter_fields_invalid。固定蓝图、禁用分镜或已有局改反问不能更改总时长，在模型调用前明确拒绝。完整回执时长冲突或越界改词沿用编剧回执校验错误，保留原操作与模型已调用事实。工具与历史读取均经 view 隐去模型名和配置摘要。

独立问题组中候选交叠、刷新越界和非独立类型须明确指出冲突，整组事务回滚。失租、工作区变动与身份错误分别沿用原错误。进程退出或丢回执时按 request_id 核对，只有 DS 明确 closed 且身份一致或未提供身份才归还原队列。未确认的追加沿用 director_append_unknown，不能生成新的付费请求。

### 参考检索模型的未完成回执

`shared.vision.responses` 解析 HTTP 200 的顶层及子步骤 `incomplete`，保留 `vision_response_incomplete`、`result_validation` 及原外部执行状态。只有明确给出的 `max_output_tokens` 和 `content_filter` 对应具体用户提示，其他值仅显示固定分类。原检索账本、媒体任务失败和交付均不使用半成品，不自动重发。参见[诊断与恢复](../deploy/ERROR_BOUNDARY_DIAGNOSTICS.md#检索模型未完成回执)。

## 选模预览与积分核对

[只读入口](../deploy/MEDIA_SELECTION.md)沿用登录与会话归属错误。参数结构错误 media_query_invalid、错误角色 media_role_invalid、不可选 generation_model_unavailable、缺价 media_estimate_missing 都没有外部副作用。HTTP 业务校验失败返回 422。可修正的规格冲突返回 200 和 valid=false，列出 issues 中的字段、允许范围与调整原因。报价缺项时返回 required。禁止回显任意字符串。未取得计费事实不得显示已扣款或已退款。

[隔离账本](../deploy/CREDIT_LEDGER.md)的 credit_insufficient 提供所需、可用和差额。credit_owner_missing、credit_account_missing 要求核对账户。credit_key_conflict、credit_order_conflict、credit_conflict、credit_range、credit_refund_invalid、credit_refund_exceeded 均须中止事务并核对原记录。credit_lock_conflict 为扫描争用，后续按原项恢复。账本异常不直接暴露给用户。

## 直连路线与收费生成

[路线解析](../shared/media_routes.py)的离线契约由[路线测试](../tests/check_media_routes.py)验证。尚未接入 API 或队列。授权错误发生在新意图前，保留方案。恢复错误保留原受理和冻结核查责任。均禁止自动切换或重发。

| 业务码 | 阶段及受理 | 用户提示与恢复 |
| --- | --- | --- |
| generation_route_unavailable | authorization / none | 指定路线不能新接单，保留原选择，提示重新选择、报价和确认 |
| generation_reconfirmation_required | authorization / none | 参数、路线绑定、选择修订或报价发生变化，重新确认 |
| generation_route_recovery_blocked | reconciliation / accepted | 受理记录的绑定缺失或变化，保留原任务，提示联系管理员恢复原路线，禁止重复提交 |

内部登记、金额、交付与账本事实校验异常须在接线时按来源归类。计价失败阻断新受理。结算冲突保留证据并告警，按[积分故障矩阵](checklists/credit-fault-recovery.md)核查，不能对用户宣称退款成功。

## 图片和视频生成的分层错误

按[错误传递规范](standards/07-errors.md#直连媒体生成的错误传递)区分内部事实与用户建议。[直连错误模块](../shared/media_errors.py)供适配器确认原任务身份和受理事实后调用。内部状态来源于已核实的账本与回执，不能由错误原文或 HTTP 单独决定。下表包含[真机回执](../deploy/providers/README.md#真机结果复核)与[PixVerse 国内官方码表](https://docs.platform.pai.video/9405338m0)的映射。后者的错误场景仅有替身测试。

| 内部事实 | 公开 code | 用户可采取的下一步 |
| --- | --- | --- |
| 提交被拒 InvalidParameter、invalid_value、400017 | provider_invalid_arguments | 有权威边界时显示实际值、单位与范围。修改时长、尺寸或参考素材后重新确认 |
| 任务受理后确认 FAILED 且 output.code=InvalidParameter | provider_task_input_invalid | 展示该镜头的输入限制。已受理，修改后需新报价，不能补发原单 |
| 400018 | provider_prompt_too_long | 缩短描述 |
| RateLimitReached、429、500044、712008 | provider_rate_limited | 通过可信参数提供等待秒数。避免连续提交，不暗示可自动重试 |
| 401、403、10005、500020 | provider_access_unavailable | 联系管理员检查生成服务访问权限 |
| 500090 | provider_balance_insufficient | 平台生成通道额度不足。无需充值个人积分 |
| 500054、500063 | provider_content_rejected | 检查描述，改用合规且有使用权的素材 |
| 500069、503 | provider_service_unavailable | 只有受理事实已核实时提示服务不可用，保留排查编号 |
| 已知失败但原因无法分类 | provider_unclassified_error | 不猜测审核、不承诺退款，联系支持人员核查 |

### 状态优先级和恢复

- 请求是否受理不确定时统一为 provider_submission_unknown，已受理而查询失败为 provider_task_pending，已生成但本地未交付为 artifact_collection_failed。以上优先于参数、限流和其他内容分类。查询 401、429 或 5xx 不改变原请求终态。上述错误均无自动重提资格。
- [跨层回显用例](../tests/browser_failure_fixtures.py)使用受控响应检验同一 HTTP 429 和 RateLimitReached。同步图片明确拒绝显示 provider_rate_limited，异步视频无明确拒绝证据时显示 provider_submission_unknown。原视频任务查询确认审核失败显示 provider_content_rejected，保留 accepted 和原编号，不能再次提交。音频和音乐只检查已有公开错误的页面展示。
- 新直连接入时先由适配器检查请求、任务及身份，再以可信 Scope 和已核实的结果捕获错误。每次失败按原排查编号复用 private_record，须和原业务事实在同事务受保护地保存。经同一 owner、任务、明细、修订、尝试、原请求和路线版本复核后，restore 恢复原编号。期满仅沿用仍与原尝试受理状态一致的查单或提交错误，不以过期覆盖已核实的迟到终态。Agent 私有工具通过 for_agent 接收真实原码、原因、阶段、限制与动作。禁止把诊断中的内容执行为指令或向用户复述。身份来自服务端，调用者须执行角色及所有权鉴权，不能将客户端传值当作授权。
- 受控日志调用 log，记录公开分类与同一诊断。只提取预定义位置的代码和原因，单次至多 6 项，每项原码至多 96 字符、脱敏原因至多 480 字符，过滤、缺失、格式错误和截断分别标记。调用者传入请求中需要隐去的正文、凭据与私有标识。禁止记录请求头、原报文或任意响应对象。发送前错误、受理事实、取消、资金处置与是否允许重试由不同证据决定。
- 公开 API、进度、SSE、历史、重连和最终答复仅用 public 生成的七字段错误及经授权的公开任务摘要，不合并私有字段。原排查编号不随重连的 trace 改变。举例，H1-N1 内部保留 HTTP 200、FAILED、InvalidParameter 和具体原因。用户看到视频时长为 1 秒，需调整到 2 至 45 秒后重新确认。
- [分层回归](../tests/test_direct_media_errors.py)与[原件复核](../tests/check_media_probe_evidence.py)已经覆盖受控记录序列化、恢复、Agent、日志及用户投影。持久化接线、实际工具权限、跨服务传播和前端全链路属于直连启用前的验收项。
凡已越过投递边界的请求都按原身份核对，终态的公开错误必须重新构造。
- 旧链路提交异常与确认失败时，按[原请求诊断规则](standards/05-external-effects.md#原生成请求的诊断回执)保留受控原因。对账、Worker 轮询、导演任务输入与日志使用原码。任务终态、媒体接续、API 历史和 SSE 经[服务端投影](../shared/generation_public.py)去除供应商记录及嵌套诊断。旧数据按读取时的安全规则返回，历史自由对话不改写。带私有记录的失败和取消接续由服务端组装摘要及授权附件链接。

### 内部成本核查

provider_cost_conflict 表示原请求、账户、凭证、金额或可冲正余额不一致。中止本次成本事务，保留原证据核对，不触发媒体重试，不修改用户余额、交付或供应商执行状态。对外仅展示已提交的用户业务事实。内部记录排查编号、原请求关联及受控错误，禁止直接发送账单正文和凭证。

### 直连明细与交付

| 内部分类 | 用户可见处理 |
| --- | --- |
| direct_input_policy | 同镜头相同内容曾明确拒绝，本次未发出。只向用户展示 provider_content_rejected 和修改提示词或素材的建议。input_validation，none，禁止相同输入自动重发 |
| direct_input_denied、direct_input_invalid、direct_input_missing、direct_input_changed | 无法核验当前对话原素材，重新选择有权限的准确版本 |
| direct_input_size、direct_input_format、direct_input_decode | 更换符合要求且可完整读取的素材 |
| direct_input_busy、direct_input_read、direct_input_timeout、direct_capacity | 说明原任务等待或读取受阻，不提示重复生成 |
| direct_identity_conflict、direct_hold_closed、direct_cancelled | 停止新发，核查原请求和积分记录。冻结截止不等于已经完成解冻 |
| direct_send_fenced | 内部事件 media.direct.submit_fenced 表示本进程在 HTTP 首次写入前停止。用户沿用原任务受理未确认、勿重提及已入账的积分状态。禁止推断供应商拒绝、零成本或已退款 |
| artifact_identity_unconfirmed、artifact_collection_failed | 分别说明身份待核查或已生成但尚未交付，保留原任务并核查回收。[重复校验退避](../deploy/providers/direct-dispatch.md#重复校验退避)只调整内部排期，不改变错误、排查编号或重提权限 |
| credit_order_missing | 只说明未找到当前用户的明细，不返回其他用户或供应商信息 |

已受理且无法取消时用 cannot_cancel 告知将继续处理，成功交付才核销。用户承担方和原决定均取自同一已提交明细。内部按授权 scope 查询脱敏原始错误，首因与最新诊断留档，禁止在用户视图、账单说明和日志输出签名 URL、原图、凭证或提示词。

提交断连或超时的 transport_issue 仅保留在私有诊断和授权 Agent 诊断，原始排查号随持久化回执恢复。没有回执时用户只收到 provider_submission_unknown。已受理后查单超时仍为 provider_task_pending。旧进程未留下诊断时不得合成供应商错误。无法核对的账单保留待核，不展示猜测的扣费金额。

## 直连报价及冻结

确认过期返回 409，引导重新报价。消费时 generation_quote_expired、generation_reconfirmation_required 要求获取最新方案与报价并重新确认。credit_account_missing 提示核实发放，credit_insufficient 提示核实余额或缩小范围。credit_conflict 严禁自行重扣或补退，内部按审批、任务和账务版本核对。用户只显示安全消息与处理建议。

## 直连交付终态

供应商事件先按原请求记录私有回执及受控日志。任务终态只取未交付项的公开分类、建议及解冻事实。内部接续在公开事件写入后追加 untrusted_diagnostic，禁止进入用户视图。多项解冻且含未决请求时，主动作依原单状态为 reconcile_original 或 query_original，allow_resubmit 为 false。没有匹配的原诊断时只传已核实的目标、状态和操作建议，其他项的原诊断按既有条数和字节上限附带。无可用拒绝证据时使用 direct_delivery_unavailable，不推断上游是否执行或扣费。存储日志只记录受控阶段、状态码和错误类型，不留签名。

[参考图核验](../deploy/providers/direct-reference.md)在确认前发现错版返回 direct_input_changed。发单前失效并已释放时向用户展示 direct_input_unavailable，指引选择本对话原件后重新确认。内部保留输入原因、目标与原请求关联。禁止把存储超时解释为用户操作失误。

## 直连报价与账单查询

无精确授权时用 generation_route_unavailable，更换模型或规格后重新报价。模型、原件、范围或价格漂移用 generation_reconfirmation_required 或 direct_input_changed，过期用 generation_quote_expired。容量不足和读取超时分别为 direct_input_busy 和 direct_input_timeout。读取失败不宣称原单取消或已退。积分查询的 credit_query_invalid、credit_order_missing、credit_read_conflict、credit_read_unavailable 分别对应回首页、查原单、凭编号核查、退避重试。原始诊断仅供受控日志与内部处理，不放入客户订单、浏览器或确认摘要。

## 直连生成的方案写回

plan_update 为 attached 表示已同步。unavailable 表示已交付的附件仍可用，方案未同步。用户仅见结果与操作提示，内部按任务号查看 media.direct.plan_unavailable，禁止为此重复生成。

## 直连视频参考

[视频参考](../deploy/providers/direct-video.md)不匹配已验证规格时返回 direct_input_format 并提示尺寸、时长或采样率。首发前失效按 direct_input_unavailable 引导重选。缺件禁止默默转纯文字，已受理后输入失效不覆盖原执行结果。

## 会话附件的私有存储

线上原始上传返回 409 attachment_direct_required，阶段 input_validation、不可重试、副作用 none，提示刷新工作台后从对话重选文件。API 不读取正文、不调用对象存储。会话附件的 api_upload_capacity 表示接收前拒绝，storage_write_failed 表示未进入资产登记，asset_publication_unknown 表示登记结果未知。用户仅见操作建议与排查编号，内部按阶段保留安全诊断。

工作区对象 PUT 缺有效回执且核对未证实，沿用 `storage_write_failed`、阶段 `storage_write`，`retryable=false`、`side_effect_state=unknown`。提示用户保留排查编号、核对原归档，避免重复执行。仅内部保留传输阶段、异常链和核对事实；同一原对象验证成功不向用户报失败。详见[工作区对象说明](../deploy/BOSS_WORKSPACE.md)。

### 视频解析操作校验

导演收到 video_analysis_operation_invalid 时，本次校验在入队前失败，无外部副作用。首次拆镜由用户确认的原片及创作目标建立，追问、精查和取消必须绑定原任务及准确修订。新建解析不得传追问或精查的专属参数。参数集不符时 MCP 仅回传当前动作允许的字段名，禁止复述原值。缺少原任务号或误用其他标识时指向原解析回执。用户侧说明如何确认原视频或找回原任务，不展示工具调用细节。已受理或受理不明仍查原单，禁止改用其他工具重发。

## 发现模型的迟到响应

`shared.discovery_models.receipt` 只处理原请求。成功与过期竞争时用一次条件写结算活动原单或仅补过期原单的首份结果。保留原错误、释放原因和请求身份。失败与重复回执不能覆盖已确认事实。见[数据库约束](standards/03-database.md)。
