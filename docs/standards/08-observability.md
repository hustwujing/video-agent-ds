# 8. 日志、进度与可观测性

## 全过程错误与工具路径证据

- 新任务、子 Agent 和接续节点必须能串联受理、排队、领取、工具选择、远端请求、结果回收、交付及清理。保留适用的 conversation/input/turn、task/job、revision、lease/execution/attempt、模型／供应商原请求、call ID 和代码版本；公开页面只显示必要排查编号。
- 错误同时按日志级别、结构化 error_code/error_type、失败状态、非零退出码、HTTP 中断和事件名识别。ERROR 字段不能因事件名中没有 fail/error 被漏掉；后续成功不能抵消先前错误。采集失败、半行、非法记录、轮转缺口和超界明确报告，不能算零错误。
- 每个错误保存安全原因、原码与有界数字明细；同类重复聚合数量，样本有界，不做逐镜额外查库。任务失败、预期故障、尚未解释的过程问题分开记录；观测程序不能自行改变原任务终态或重试副作用。
- 分镜模型原请求、响应恢复、预算拒绝及工具禁止重试事件必须携带真实 `error_phase/side_effect_state` 和安全原因；按实际状态保存 `model_completed`、响应字节、修订或已用／本次／上限数据。禁止重试的 `retry_limit=0` 表示本次不允许重试，不表示已经消耗过若干重试。预检与实际发送使用同一结构化 JSON 请求编码，包含 `response_format`，预算不得漏计协议字段。
- 显式审片的 `video_review.*` 日志必须从媒体 CLI 转发到宿主，保留原请求号、错误阶段、外部结果状态及真实额度／剩余时间／回执重落次数；有错误码的记录使用 ERROR。转发只接受固定诊断字段、有界整数和布尔值，原因继续脱敏截断；不转发模型正文或子进程提供的宿主任务身份，不增加 SQL 或外部调用。
- 工具路径记录实际工具、调用身份、输入摘要／版本、结果类别、必要的重试或降级原因，不记录提示词正文、密钥、私有推理。验证专用工具优先、无同参循环、无未授权重试／换路由、无重复付费；不能仅根据最终产物或工具调用总数判断路径正确。
- 编剧首次正常发布操作在 SQL 提交后写一次 `script_writer.published`，沿用当前 turn、call 和任务身份，记录动作、修订、稿件版本、制作模式、状态和原模型请求号。确定性改稿和转拍摄没有模型请求号。读取、重复受理、恢复不补造首次发布日志，缺少证据不得认定首次发布路径通过。不得写入角色名、台词、提示词、会话正文或对象引用。
- 宿主 MCP 的每次实际调用绑定独立 `call_id`，`mcp.start/end` 及内部重试／错误事件共享该身份；只能继承可信调度上下文，不能使用模型参数提供的身份。结束记录实际 `outcome`；未知副作用保持 `unknown`，工具失败和进度发布失败分别记录。日志变化不增加 SQL、重试或业务副作用。
- 真机验收按[统一过程验收](12-testing-release.md#所有真机-case-的统一过程验收)保存采集范围、时间／游标、来源摘要和缺口；不得为收集证据创建高频业务轮询、全表扫描或额外付费请求。
- 验收原始 stdout 与服务日志必须在数据盘私有目录有界保留，公开摘要继续只包含白名单字段；不能只保存摘要和无法复核的原文 SHA。连续轮转只允许在原角色日志锁与原 inode 均可证明时按生产数字轮转协议接续，记录各段偏移、长度和 SHA。找不到原段、锁被替换／忙、超限或写盘失败均报告证据不完整及安全原因码；不得为补证据重提原付费请求。实现与恢复见[验收证据保留](../../deploy/ACCEPTANCE_EVIDENCE_RETENTION.md)。
- 共享日志中无 case 标签的外部错误不能仅按不同会话忽略。独立重审须重新核对两个原快照的完整日志范围／SHA／绝对偏移、原行 SHA、conversation/job/turn/trace 四身份与原 SQL 快照唯一 job 归属，由宿主生成绑定原 collection／claim 的逐条 registry；case 自报无效。全部观察和原失败报告保留，未知、自身或歧义错误继续失败／待核查，不添加 expected-error 豁免。重审不重跑业务，具体边界见[既有日志归属复核](../../deploy/V6_RECORDED_LOG_OWNERSHIP.md)。

素材发现的部分失败必须保留可查原因：每次检索最多 16 组来源失败，首次异常写入私有 `discovery-failures.jsonl`，包含脱敏原因链与栈位置；公开警告只提供业务码、数量和排查编号。私有单条 16 KiB、4 MiB×3 轮换、50 ms 锁等待，写入失败明确 `evidence_saved=false`，不得改变已有结果或授权重试。该约束随 V4 素材发现协议启用。

图片下载包装异常必须用显式 cause 保留原 InvalidURL／IncompleteRead／HTTPException；不能只留下包装后的 ValueError。公开分类只沿最多三层异常链识别固定类型，输出 invalid_url／incomplete_response／http_protocol_error 和 image_download 阶段，不复制地址、响应或异常正文。检索两条候选下载路径都遵循相同规则，原候选／线程／请求次数及取消围栏不变，见[参考图片传输隔离](../../deploy/REFERENCE_IMAGE_TRANSPORT.md)。

B 站只读检索的 `reference.search_outcome` 失败记录保留固定 stage/reason/outcome/error_code/error_phase/side_effect_state 和有界 http_status/api_code，`retry_limit=0` 不构成重试授权。`response_diagnostic` 另外记录固定解析阶段、白名单异常类型、实际响应状态（包括 200）、归类后的 Content-Type、响应／解压字节数、SHA256、前 256 字节的固定格式分类、JSON 行列／偏移及八个固定路径的类型或缺失标记；不遍历任意响应键，不复制字段值或异常参数。父 Worker 按同一白名单重新校验，结构摘要小于 2 KiB，失败才输出；最多沿用一次原始读取和原 2 MiB／解压 4 MiB 预算。此诊断同步进入有界私有失败证据，不进入公开 warning。宿主在 INFO 配置下保留 ERROR 事件，重新绑定自身任务上下文，不接受 CLI 传来的 job/turn 身份、query、Cookie、URL 或响应正文。公开 warning 仅附原有限状态数字和固定分类，不能从未留存的旧引导／搜索错误推断其 HTTP 状态；详情 412 仅证明原详情端点拒绝，不证明其他端点也返回 412。该诊断不增加 SQL、模型请求或远程重试。具体故障与恢复验证见[响应解析诊断](../../deploy/REFERENCE_RESPONSE_DIAGNOSTICS.md)。

## 直连媒体生成的诊断证据

本节是[新直连路线](13-media-providers.md#错误日志与进度)的启用要求。下文 UpDream CLI 的项目、节点、字段及日志格式只约束原实现。诊断遵守[内部事实与公开错误](07-errors.md#内部事实与公开错误)的身份和用途限制。

1. **保留原始原因。** 在适配器首次捕获失败时提取实际错误来源、操作和阶段、传输状态、上游各层机器码与脱敏原因片段、受理和终态证据、失败字段、实际值、阈值及单位。保留已知异常类型、受控调用位置、时间及原排查编号。解析失败保留错误位置、预计与实际结构及截断情况。只看到包装层错误时不得虚构底层原因。
2. **贯通原请求。** 在正常日志级别即可按排查编号找到受控失败详情。按真实工具调用、原任务明细、修订、尝试、路线及请求身份关联私有持久记录、日志、Agent 回执和重读结果。分别记录观察到响应、SQL 提交或回滚、通知、对账和最终处置。提交前观察到的响应不能证明已入账，日志不能充当业务恢复的唯一来源。
3. **先校验再记录。** 只提取协议指定位置的有界字段。来源及接收端均校验类型、格式、深度、数量和序列化字节数，宿主重新绑定可信身份。错误码、追踪号及原因片段也按不可信数据处理。清除控制字符和伪造日志分隔，过滤凭证、签名地址、用户正文、提示词、媒体内容、私有路径和其他账号信息。禁止直接序列化响应、请求头、任意扩展字段或异常字符串。无法安全保留的片段只记录缺失原因和可验证的结构事实。DEBUG 也遵守该边界。
4. **限制诊断成本。** 为单次读取、字段与异常链、单项累计、批次、Agent 上下文、磁盘轮转、保留期及写入等待设上限。先限制读取和处理量，再对脱敏输出执行总字节校验。保留首因、关键变化、最终处置和重复次数，超限标记缺口。文件仅在数据盘私有目录按角色受控访问。指标标签使用有限类别，禁止把原码自由文本、任务号或排查编号作为无界标签。
5. **独立记录附加失败。** 私有日志写入、诊断读取、字段校验或转发失败应当有独立的有界错误记录及完整性标记。不能掩盖主错误、解除执行围栏、触发生成或伪造诊断完整。权威业务落账失败按原身份恢复。记录诊断不得额外轮询供应商、逐项查库或为补证据重放付费操作。

## 结构化日志

使用 `shared.telemetry.event()` 输出单行 JSON。事件至少包含时间、service、pid、event；按场景绑定：

- `trace_id`、`request_id`、`client_message_id`
- `conversation_id`、`turn_id`、`root_turn_id`
- `job_id`、`provider_job_id`、`execution_id`、`approval_id`、`asset_id`
- `kind/status/phase/error_code/error_phase`
- `duration_ms` 与明确的 `timing_scope`

日志字段使用稳定名称。不要在 message 字符串里拼一段无法聚合的半结构化信息。

素材同步失败必须保留 `trace_id/node/sync_service/phase/error_code/error_type`，区分同步锁、索引状态、Milvus 健康、状态上报、废弃缓存回收和本进程缓存清理；索引落后同时保留当前及已应用版本。Milvus 健康检查默认布尔接口不变，但同步调用必须取得原始异常，不能先吞掉再只记 RuntimeError。INFO 模式下将脱敏异常链保存到私有 `material-sync-failures.jsonl`：最多三层原因、每层最多八个位置、单条 16 KiB，4 MiB 轮转加两个备份；文件锁最多等待 50ms。日志没有请求正文、源码行或局部变量，详细原因不进入公开状态。状态行保存机器码和排查编号；状态上报自身失败另记 `library.sync.report_failed`，诊断存储失败须保留原错误身份及 `evidence_saved=false`。下一次完整同步成功记录同排查编号的 `library.sync.recovered`，使用 previous_error_code，不能让恢复事件被当成新的失败。

只读日志巡检使用 [observe_logs.py](../../scripts/observe_logs.py) 识别结构化错误，不能只匹配事件名称：中性 `*.end` 的非空 `error_code/error_type`、`status/outcome` 失败状态或 `unknown`、显式 ERROR/CRITICAL/FATAL 级别（`level/levelname/severity`，以及 `levelno` 40–50）、HTTP 4xx/5xx、非零命令退出码、显式失败及不完整响应均须保留。`unknown_status/unknown_outcome` 表示本次结果尚未确认，不能等同已确认失败；两者均进入有界过程信号摘要。`outcome` 样本只保留固定状态词表，不复制任意正文。中间尝试失败与业务终态分别核对，后续成功不抹去诊断。每个日志源每次最多读取 256KiB，计数标签最多 128 个加溢出桶，样本最多 20 条，仅保留脱敏受控字段；不输出消息、参数、正文或完整异常。非法行单独计数，整块没有换行的超长记录显式报错；半行留待下次读取，解析成功后才能推进私有检查点。

## 生命周期事件

原生工具回执必须按协议判定，不能把可选字段缺省当作缺失回执。Claude 的已收到 `tool_result` 在省略 `is_error` 或明确 false 时表示成功，true 表示失败；非法字段值或互斥的 `status/is_error` 同时出现保留 unknown。异步 `status=running` 不闭合调用，只有原调用的 completed/failed 才闭合。没有收到回执、身份不匹配、进程退出或事件缺口仍不能证明成功；保留原 execution/revision/native_call_id 和有界汇总，不新增重试或用成片完成覆盖工具失败。

沙箱数值验收的失败诊断应包含准确指标、预期值和实测值，并分别核对帧率、实际解码帧数等不同条件；缺失测量不能默认为零或成功。帧率比较使用有理数值，不能仅比较表示形式。只记录有界安全数值和缺失标记，不复制完整探测 JSON、用户文本或路径。仅有 AssertionError／组合断言且缺少当时实测值时，必须明确无法判定具体失败项，禁止用最终修正产物倒推原原因；模型提示不构成运行时必然遵守的证明。

每个异步对象至少有：

- `*.enqueued/queued`：事务已提交。
- `*.start/started`：Worker 已领取，记录 queue wait。
- 阶段变化：只在实际阶段变化或固定采样周期记录。
- 外部 `submit.start/end`、`wait.start/end`：带原远端 ID 和单次耗时。
- `*.result.prepared`：结果准备完成但业务事务尚未提交。
- 既有 UpDream CLI 原任务查询的错误字段兼容对象和字符串；Worker 轮询的 `reason` 与后台对账的 `terminal_reason/upstream_error_code` 必须保留有界脱敏失败详情。只读取固定错误字段，截断正文标记后的内容，总原因最多 280 字；详情可进入私有日志、[原请求诊断回执](05-external-effects.md#原生成请求的诊断回执)与授权 Agent 接续。不得进入公开回执、参与拒绝分类或重试判断。只有原身份匹配且返回明确终态的对账才记录终态诊断。
- `*.end`：最终事务成功后的唯一终态日志。
- cleanup start/end/retry：资源回收独立记录。

终态判断以数据库状态与完成事件为准，不能用“最后一条日志看起来成功”代替。只读轮询必须保留尚未结束的任务身份，不能将创建主键顺序视作完成顺序；同一快照读取活动集、新增行和原未终态行，持久检查点与积压分页均须有界。归档但尚未终态的历史行退出待观察集合，不能伪造完成；已归档的实际终态仍可核对。

## 时间口径

- 追加消息保留自己的 root、queue_wait_ms 和 processing_started_at；原生确认后发自身 turn.started，终态从其持久 started 事件批读时钟。delivery=append/origin_turn_id 只用于关联，不能把父轮次耗时或身份冒充子消息。原生模型步骤、工具及 assistant 事件使用实际消费的 inputTurnId。
- 使用数据库时间生成 queued/started/finished 的跨实例业务时间。
- 单进程耗时使用 monotonic clock。
- `queue_wait_ms` 首次领取后冻结；恢复和轮询不重算。
- `processing_elapsed_ms` 跨 Worker 连续；`workflow_elapsed_ms` 关联原始 root turn。
- `worker_attempt duration_ms` 只能描述当前尝试。
- confirmation wait、外部等待和系统排队分别记录，不互相冒充。

## 用户进度

- 进度事件必须是有限状态集合，前端有对应的非技术化文案。
- 阶段由实际执行工作的 Worker 上报，前端只做稳定码到文案的映射；禁止根据等待时长、日志字符串或文件名推测阶段。
- `publishing` 只表示外部工作已终态且结果正在持久化；仍有 accepted/unknown/submitting 工作或本轮已失败时不得上报。
- 重复阶段通知不得重置“本步骤耗时”；阶段必须单调推进，恢复时允许进入明确 recovering/retrying。
- 对用户可见字段完全相同的重复进度在数据库事件前去重；纯进度刷新必须保留浏览器阅读位置。
- 多项任务显示实际 item index/total、completed/pending；未知总数不编造。
- 部分生成对象明确拒绝时，在原拒绝落账后发布 `provider_rejected` 进度；已有受理请求继续按原身份查询。`generation_counts` 同时保留 completed/pending/failed 和固定公开原因 reasons，后续等待、下载及历史重放不能隐藏部分失败。按对象合并不同路线：已完成优先，其次受理／未决，均无时才计明确失败；不能把 unknown 算成拒绝。进度不更改父任务终态。摘要复用原进度事务的一次供应商查询，按 job 唯一索引最多读取 301 行，超过支持的 300 条回执明确拒绝生成不完整摘要。取消、旧租约和事务回滚不得发布进度。详见[部分生成失败提示](../../deploy/GENERATION_PARTIAL_FAILURE_PROGRESS.md)。
- 生成 CLI 的 `batch_progress` 将带原任务号的等待／回收计入 `waiting`，不得累加到 `failed` 或显示为“失败/中止”。内部兼容结果的 `halted` 仍表示本轮未完成，必须同时检查 error code 与原 task ID；它不等于业务终态或整批致命中止。
- 外部系统无法提供队列/推理区分时显示“正在等待服务返回”，不要猜测。
- 用户显式要求的视频理解必须绑定原后台任务和原模型请求；未知结果、明确拒绝或已完成但无法解析的回执均不得自动切换模型或重发。已完成回执复用原文解析，语义失败不能伪装成技术检查通过。显式离线测试必须标明“离线检查”，不能冒充外部服务不可用。
- 不逐 token、逐帧或每 0.5 秒写 MySQL；流式阶段做内存去重和按配置采样。
- 参考发现／解析 CLI 的有限阶段先在宿主合并，每次 CLI 最多依次发布查找、整理、
  解析三类进度；重复和回退不能先进入 SQL 再去重。仅采用宿主任务身份与固定文案，
  原租约、取消、终态围栏继续复核；观测失败停止本次观测，不能重试业务或从进度
  推断任务完成。见[追源进度契约](../../deploy/SOURCE_TODOS_PROGRESS.md)。
- 中间脚本错误保留后台事件，终态成功时前端不展示。
- 文件交付型沙箱的模型正文、内部路径、FFmpeg 参数和校验明细只进入内部诊断／终态执行摘要；用户任务卡展示已核验文件、友好阶段和导演总结，并可展示经专用 report_progress 通道提交的简短公开工作通报。通报不是原始模型正文、推理或完成凭据。`result_mode=text` 才把模型正文作为 `job.text` 交付。
- 音频结论按证据分层：`has_audio`、非静音和音量只证明技术音轨存在；只有真实 ASR 引擎与非空转写才能称为“实听”、断言具体台词或匹配率。画外音和内心独白不检查人物口型同步。
- 通用 `expect_audio` 仅表示预期声音，包含音乐、音效及人声；缺音轨／近似静音的技术提示不得写成“缺配音”，不能把音频流或音量测量冒充人声检测。真实静音仍按原技术规则报告，不因修正文案降低检查标准。
- 用户明确确认成片是否必须有声音后，导演通过 `plan_patch(stage="post_audio", payload={"expect_audio": boolean})` 持久保存到 `post_assembly.expect_audio`。此字段只声明验收要求，不更改已生成片段、混音或配音；缺少音频文件不是允许无声的证据。成片验收优先使用该明确要求，允许无声时不要求配音；未声明时沿用既有音频期望，不能默认放宽。报告保留期望来源和计划版本，原历史失败记录不覆盖。
- 导演自由文本在发布前执行统一内部元数据边界检查；包含仓库实体 ID、运行／任务字段名、portable path token、宿主或沙箱绝对路径的句子／行不进入用户事件。该规则按命名空间生效，不按用户、模板、角色、会话或故障样本文案特判；原始输出只保留在私有受控 trace。
- 用户可见的分辨率、横竖屏、时长、字幕数和文件数必须来自当前产物的结构化回执或技术验收字段；禁止凭模型记忆填写、交换宽高或引用旧版本元数据。
- 通用沙箱不得套用“处理画面和声音”等固定业务步骤；只按实际模型请求和工具生命周期展示有限的活动类型、次数和耗时。不能解析脚本或模型推理猜测业务进度。
- 活动快照含受控类型、内部去重编号和计数／时长，以及可选公开通报 reports；最近操作和通报各最多三项，宿主校验并剥离额外字段。未知总量不显示百分比；最近活动时间只是事件新鲜度，不代表任务必然正常。
- 完整快照复用已有进度事件与历史恢复，连续批次合并写入；本地计时不制造周期 SQL。迟到活动不得覆盖验收或终态，旧修订和乱序事件不得覆盖新操作；旧运行时没有明细时明确提示，不在线替换已下发脚本。

## HTTP 与流式响应

`api.observability.TraceMiddleware` 记录 route、method、status、response bytes、response complete 和 client disconnected。

- 200 但正文中断必须 `response_complete=false`，不能算成功下载。
- 上传/下载保持流式背压，观测层不能为记录正文把全文件读入内存。
- DEBUG 捕获有 64KiB 边界、轮转和 24 小时清理；正常 INFO 不捕获请求正文。
- 已退出 CLI 的异常和非法结果必须在 INFO 模式下保留受控失败证据：仅异常类型、脱敏原因、最多 8 个文件名/函数/行号及身份；原始 stdout/stderr 只存大小和摘要，不复制用户正文或模型推理。独立私有日志每条最多 16 KiB、当前文件加两个备份总计最多 12 MiB；多进程统一文件锁，获取锁最多等待 50ms。诊断失败记录 cli.failure_evidence.failed，不能覆盖业务结果、触发重试或向公开事件泄漏正文。成功输出、超时/取消和原有外部副作用判断不变。
- SSE 记录连接准入、游标、重连和释放，不逐 heartbeat 写数据库日志。
- activity 缓存竞争记录 `activity.snapshot.uncached` 与 `changed_during_load/lock_lost`，对应成功读取而非任务失败；真实查询拒绝记录 `activity.snapshot.unavailable` 的有界原因和异常类型。不得只记 503 而丢失分支原因，不输出缓存正文或凭证。
- 已读取后的缓存写入／解锁异常分别记录 `activity.snapshot.cache_write_failed/cache_release_failed`；不覆盖业务读取结果，也不掩盖原鉴权或 SQL 异常。
- 本地素材包状态上报失败记录 `material.cache_report_failed`、精确版本、目标状态和异常类型；它不能覆盖已验证包的可用结果或原始校验失败，也不能把上报失败记作下载失败。
- 素材预览查找缺失记录 `material.preview.unavailable`，保留 error_code、catalog/conversation 范围、会话标识、invalid_path/no_bound_version/no_current_item 原因及逻辑路径 SHA256。不得记录用户路径正文、查询参数或增加诊断 SQL；HTTP 记录继续关联 trace 和异常位置。
- SSE 配额投影只由准入路径的独立单键事务创建；释放与过期回收只按统一顺序锁已有投影，避免唯一键初始化与释放并发产生锁升级死锁。
- SSE 准入在独立单键事务中初始化配额；离线重建后没有权威 reservation 的软删除 key 必须原子恢复为零计数。已有有效 key 的计数必须原样保留，不能用恢复逻辑清零活动连接或掩盖有效投影漂移。

## 保密和存储

- `telemetry.scrub()` 必须覆盖 authorization、cookie、password、secret、credential、signature、API key、token 和带查询签名 URL。
- 常规日志不记录图片/视频正文、完整 prompt、模型推理内容和用户文件内容。
- 原始异常也要先 scrub。跨服务传递的异常栈只给文件名、行和函数的受控摘要。直连生成的公开错误不得包含栈信息。
- 日志、诊断、PID、缓存全部位于数据盘；使用 `service_runner.py` 轮转，不写 systemd journal 大量正文。
- 不提交日志和私有故障样本到 Git。

## 必须可观察的容量指标

- API 各请求类拒绝数、并发和处理 P95。
- `http.admission.rejected` 按原采样周期汇总状态码与 `rejection_counts`：由实际拒绝分支提供请求类别和速率／普通并发／总并发／控制预留／上传并发／资源连接原因。标签只允许 9 类（含 unknown）×8 原因（含 unknown），不含路径、账号或正文；不得逐拒绝写日志、查库或新增远程调用。并发检查、令牌扣减、Retry-After 和释放行为保持同一原子准入契约。历史只有状态码的记录不能据此补猜具体原因。
- MySQL 活跃连接、控制预留、锁等待、慢查询。
- 各队列数量、最老等待、每分钟完成量和账号公平性。
- SSE 当前连接、拒绝、租约回收和重连率。
- Worker lease 恢复、重试、清理积压和沙箱残留。
- 对话删除作业的 `provider_reconciliation_pending` 表示原供应商请求仍待核对；监测延迟时保留作业游标、原 request/task ID 及外部在途占用，不能报告为删除完成。归档未决记录仍占额导致的拒绝需要原请求对账，不清零、不自动重提。
- 供应商在途、提交速率、unknown/collection failure。
- Milvus revision lag、Indexer leader/standby、构建时长和校验失败。
- 素材缓存 bytes、预留、下载、错误和 GC。

服务巡检必须对固定部署 unit 集合记录 `InvocationID`、进程启动时间、`MainPID`、加载／运行状态及 `NRestarts`。`NRestarts` 仅表示 systemd 自动重启计数，不能据此断言没有主动重启。相邻快照按启动身份比较；旧快照缺少身份时依次使用进程启动时间、非零 PID 变化，并标明证据来源。首次采样只是基线，缺失／不健康 unit 和采集失败必须显式呈现，不能把空结果当作全体健康。采样只能证明观察到的变化，不能推断期间准确重启次数或触发原因；原因需结合有界的服务／系统维护日志核实。实现见 [服务观测脚本](../../scripts/observe_services.py)，超时、字节和 unit 数量均有上限。

当前阶段表和日志口径详见 [工作流可观测性](../../deploy/WORKFLOW_OBSERVABILITY.md)。

归档且未终态的导演/媒体身份退出活跃 pending 时，必须单独输出一次 `archived_unfinished` 异常及原状态；创建页积压时用独立有界身份集去重，不得静默丢弃或伪造完成。导演 `interrupted` 属于失败终态，必须纳入增量失败报告。旧检查点已经跳过的历史需按已保留证据追查，不能声称新字段能还原全部过去。

沙箱中间命令失败的首条及最近 8 条脱敏诊断保留于内部任务状态，按 execution 的事件 sequence/revision 定位；监控读取元信息或针对异常有界读取诊断。任务最终成功不等于中间失败证据应被清空；原始诊断不进入用户事件和常规日志。

历史 edit_script 的失败接续继续保留有界 script_diagnostic，供导演读取具体异常；公开结果和所有事件只含归一化原因及排查编号。不能在发布 job.failed 后通过 turn.queued 把私有诊断重新泄露到 SSE。执行错误、状态提交失败和诊断读取失败分别记录，不因诊断补充自动重放原脚本。

文件验收必须逐项保留原用户交付条件，实测数据来自重新打开最终文件；执行回执 completed、摘要或缩略图不等于内容语义验收。针对一个疑点的补充检查不得遗漏原要求，未验证或证据矛盾的条件必须说明，不能把局部通过概括为全部合格。按实际文件类型选择检查方法，不强制解码任意附件；检查和同任务修复继续受原时长、模型调用、输出字节及准入预算约束，不自动重提已结束的用户任务。

模型识别中的疑似缺陷必须保留不确定性，不能称为人工确认或已定位事实；应与当前原文件、具体位置和已有实测对照，同一模型重复识别不构成独立验证。未定位时不得承诺清除／修复，不为消除模型疑点自动重提已结束任务。用户授权继续核查时说明可能无需改动；原件与结果内容相同应报告未改动，未检出结论只覆盖已执行检查，不得冒充已经修复或所有内容均正确。该规则由导演运行提示词约束，不是宿主对任意文件语义的确定性判定。

原始要求与导演子任务分别下发；发生文件名或内容要求冲突时，模型应提交 blocked 并指出冲突，不静默改名或把局部检查宣称为原任务全部合格。原文快照保存在任务私有 payload，不进入常规日志、事件或 Git。原文传递是程序保证，通用自然语言条件的理解仍由模型执行，不能称为宿主已独立证明全部内容质量。

沙箱执行 Agent 主动使用 edit_kit.report_progress 汇报当前行动或已观察到的结果，三种 Harness 使用同一说明和受控文件通道，不额外调用模型。单条最多 160 字，每修订最多 48 条、至少间隔 5 秒，重复正文不再发布；通报缓冲最多 64 KiB，非阻塞写入失败不影响实际处理。模型推理、原始正文/脚本/工具输出不进入此通道，已知内部路径、凭证标记、URL 和内部身份拒绝公开。自然语言是否准确仍取决于 Agent，不能用通报更改系统状态或替代产物核验。通报复用已有有界 activity 事件和历史恢复，不新增 SQL 查询、连接、周期轮询或模型请求；原事件总字节上限不变。

视频质检报告的 engine 对应实际调用的配置模型，摘要不得写死其他供应商名称或未经计量的“零输出 token”“单次前向”承诺。结构化评分和叙述路径都必须保存实际 audit_scope：audio_evidence=technical_only 时明确未听验台词及口型同步；只有有效 ASR 转写可声称台词转写核对，ASR 不构成口型独立实测。模型估计分数不是独立测量；历史报告保留，不为修正文案重放付费验收。

执行详情默认收起，卡片突出最新通报；最近更新时间使用自然时间文案，不显示 00:00 前。阶段仍由 Worker 决定；验收、发布、终态不能被同修订迟到通报覆盖。宿主在原 lease/对话锁事务中核对 execution_revision，旧/未来修订不发布也不推进游标；取消和丢租约仍拒绝写入。新运行时按原 execution 固定下发，存量执行无通报时展示原真实阶段，不伪造内容。

供应商未返回 task_id 的提交失败必须在普通 provider.submit.end 日志保留上游错误码及经过 safe_reason 脱敏、压缩空白并限制 280 字符的 reason。详细原因不能只依赖 DEBUG；公共用户错误仍用机器状态及排查编号，不回显上游正文。

该事件同时保留本系统原 request_key 与上游返回的 provider_node_id（若有），便于按原项目／请求对账。节点字段沿 receipt 白名单处理；详细正文不落账本，也不随公共错误返回。未知错误只丰富原回执，不能从节点存在、节点失败或空历史推断未扣费并重新提交。

provider.submit.end 描述已收到的供应商响应，在租约校验和回执写入之前记录，避免迟到响应遇到 LeaseLost 时连节点证据也丢失；它不代表 SQL 状态提交成功。失租部分回执只补原账本缺失的白名单字段，不能覆盖最终计费证据或复活任务。

供应商 submit/wait 日志须贯通子进程和父 Worker 的 INFO 转发：保留 request_key、provider_project_id、tier、任务/节点身份；恢复查询使用账本的原项目。响应失败只提取固定深度的 message/reason/detail 字符串，单项处理最多 8192 字符、合计公开到内部日志的 reason 最多 280 字符；不序列化响应、参数或模型正文。token/credential/access-key/signature 及带引号、含空格的凭证赋值必须脱敏。runner 抛异常仍记录对应 end、异常类型、最多八个位置、耗时及安全的 errno/timeout/exit_code 后原样抛出，不打印包含命令或 stdout/stderr 的异常字符串。accepted 与轮询终态同样先记录供应商观察结果，账本写入失败另记 provider.receipt.failed；观察日志不能当作 SQL 提交证明。未知结果不触发备用提交，诊断不增加 SQL、远程请求、轮询频率或日志事件的正常成功路径数量。

MCP 工具失败在普通 mcp.end 日志保留归一化公开错误 message 经 safe_reason 处理后的 reason（最多 280 字符），不依赖 DEBUG 才能定位字段错误；仍保留 code/phase/trace/type/site，不记录原始参数、异常正文或模型推理。


图片内部执行器输出 design_progress 的本轮完成/等待/异常/目标计数，属于 CLI 有界进度，不宣称整项任务或前端百分比完成；用户阶段仍由既有供应商/Worker 状态提供。图片线程未捕获异常记录 generation.image_worker_failed，带目标编号、公开排查编号及最多 3 层异常/每层 8 个栈位置的脱敏诊断；父进程在 INFO 转发，不因 CLI 返回合法 JSON 吞掉内部错误。不向公共事件写异常正文，不据此重放未知请求。

SSE 名额拒绝在已有 `http.server.end` 中记录固定词表 `sse_rejection_reason`：owner、conversation、local、cluster、database。不得为诊断额外查询配额或逐请求新增日志。入口速率拒绝沿用聚合 `http.admission.rejected`，不能把 429 一概解释为全局流量高。提前本地拒绝尚未路由匹配，不额外解析用户标识。

素材导出权威记录保留 queued/running/终态、packing/publishing 阶段、冻结素材总数、已校验数量和原包字节数。前端以「已受理／打包中／正在保存／已完成／导出失败／取消中／已取消」表达；上传前完成全部原包打包不代表已可下载。SQL 进度写至多每 5 秒一次（阶段结束另写一次），不得按块或素材逐条查库。任务中心恢复持久状态，后台错误类型日志与公开失败原因分离。
沙箱分配/准备/清理异常在 INFO 保留原 job/allocation 身份、异常类型、安全原因最多 280 字符和最多 8 个栈位置；控制子进程仅传回这些字段，不输出凭证、命令参数或 SDK 原始正文。未知释放必须保留 remote_outcome=unknown、local_occupancy_released 和原期限，并进入 SQL review 队列；清理事件区分远端已删除与仅本地释放，不能把本地 cleanup 完成当成远端取消证明。

沙箱网关遇到任务调用次数或上下文预算不足时，在事务退出后记录一次 `sandbox.model_budget_rejected`。只带任务与执行身份、通道、计数模式、状态和错误分类，以及原行锁下的剩余次数、剩余预算、本次输入估算和最低输出预留。次数先耗尽时后两项为零，表示未执行上下文检查。禁止为诊断再次查库或记录请求正文、能力、请求摘要、密钥。拒绝发生在本次上游意图创建前，不得将预留估算当作已结算用量。见[模型生命周期](../../deploy/MODEL_REQUEST_LIFECYCLE.md)。

模型网关日志保留原 model_request_id、job/execution、HTTP 状态、未知错误码、响应字节数和最多 8 个异常位置；不记录提示词、响应正文、密钥或 capability。期限释放和迟到记录与原账本关联，不冒充远端取消。

导演模型代理 `model.http.stream_error` 与失败的 `model.http.end` 必须保留 `error_code/error_phase=model_request`、固定原因、原请求身份、真实 `request_sent/response_bytes` 和副作用状态。原因区分发送前连接失败、发送后断连/超时、缺少终止结果、HTTP 明确拒绝/结果未确认，以及结果已完成后的交付失败；后者不能把原 completed 改为 unknown。`request_sent` 只表示已开始尝试发送，不证明供应商受理。成功 end 不生成错误分类，未知请求不因此重试；诊断不记录异常正文、提示词或凭证，不新增 SQL、网络或日志事件。见[导演传输诊断](../../deploy/V6_DIRECTOR_TRANSPORT_DIAGNOSTICS.md)。

素材导出打包进度独立于后台转存：completed 即可下载，不以等待 BOSS 为由虚增百分比或撤回完成状态。后台以 material_export_transfers.state/attempts/verified/next_at/error 观测重试及清理；记录原身份和摘要，不记录 BOSS 签名 URL。

导演原生 turn/end 失败在 INFO 保留实际 inputTurnId、native_reason、native_error_code 和 evidence_saved；不再只记录 finish_reason=error。只将选取的错误码及脱敏、最多 280 字符的错误消息写入私有 director-failures.jsonl，复用 16 KiB 单条、4 MiB×3 轮换及 50ms 锁预算；不保存整个通知、工具参数或模型正文。诊断失败不能更改原业务终态、重复模型请求或阻断会话释放。

沙箱创建子进程失败记录 `sandbox.create.failed`，携带原 job_id/allocation_token、异常类型；SDK 明确错误增加脱敏 reason 和有界 frames。超时/输出超限只记录类型，不记录捕获的 stdout/stderr、API key 或 envd token；原 SQL 分配身份保留用于对账，不将进程失败解释为供应商未受理。

外部提交失败必须同时保留规范化错误码、原 CLI／供应商码、HTTP 状态及判定证据。UpDream 固定保存 submission_error 的 cli_code/backend_code/http_status，不保存任意 details、提示词或凭证。导演上游拒绝诊断沿用私有 director-failures.jsonl（0600、4 MiB×3、有界锁），保存原请求号、HTTP 状态、capture_state、截取字节数与哈希及脱敏原因；哈希仅代表实际截取片段，不能冒充完整响应。INFO 不含原错误正文。诊断写入失败不改变拒绝／未知结算，也不能恢复历史已经丢弃的错误内容。

后台 `provider.reconciliation` 在查询未确认时同时记录受控的 lookup_error_code、lookup_http_status、lookup_backend_code 和 lookup_reason（固定错误字段、脱敏且最多 280 字符）；本地 CLI 配置错误不能只剩 INVALID_ARGUMENT。日志不能含原命令、密钥、任意 details 或请求正文，不增加成功路径事件或远程查询。查询错误与原生成请求的拒绝严格分开。

sandbox.create.failed 保留实际创建 POST 的 http_status/outcome；sandbox.creation.rejected 记录原 allocation 身份、归一化 code 及 allocation_closed。这不等于媒体资源投影已释放：投影仍由原 cleanup 事务只释放一次，job.cleanup.completed 的 remote_outcome 必须区分 rejected/deleted/unknown，不能将拒绝解释为删除成功。固定 SDK 的回执观察适配器只存在于短命创建子进程，不能全局修改父 Worker 的 SDK。

准入审计 admission.audit.failed 使用 ERROR，区分 counter_mismatch、scan_limit、query_failed、executor_lost；包含 category、phase、task_count、recorded_total、total_delta、checked_counter_rows、mismatch_count、duration_ms、totals_complete、consecutive_failures 和 retry_after_seconds。最多十条 differences，各含原 category、owner_id、scope、actual、recorded、delta、reason；samples_truncated 明示截断。缺失计数与零计数按相同有效数量比较，记录 missing_or_zero_counter。超限数字仅是已读取下界，超时不能报告计数错误；保留数据库 errno、异常类型与最多 280 字符脱敏原因，不输出 SQL、凭证、任务正文。报告落账后才输出结果日志；失租只记录 discarded，不发布过期结论。

快照 lock_busy 记录 activity.snapshot.refresh_pending，不能计为依赖故障；state.read.unavailable 必须记录具体 error_code/error_type/error_phase、有界脱敏 reason 和 error_site，并关联公开 reference。正常素材索引追赶记录 library.sync.pending 与已应用／目标 revision，不生成失败诊断；明确索引错误、读取失败、健康检查失败、清理或状态上报失败仍进入原有私有诊断链。pending 不代表恢复，只有 ready 才记录先前故障 recovered。

鉴权失败在既有 http.server.end 记录固定词表 auth_rejection_reason 与 error_phase，关联原 trace/request；无需新增 SQL 或持久诊断行。必须区分缺少凭证、格式异常、已知过期、撤销、记录不存在和依赖读取失败；禁止记录 Cookie、token 或其 hash。具体错误与用户 reference 可互查，已有历史 401 缺失的原因不得凭空回填。

共享视觉模型的 `vision.headers` 失败事件与 `vision.end/vision.responses.end` 必须保留实际 Failure 的 `error_code/error_phase/side_effect_state`、固定 reason 和真实 HTTP 状态（headers）；`phase` 仍表示传输阶段，不能代替错误阶段。`request_sent` 仅表示 POST 已开始尝试，不是远端受理证明。未确认 HTTP 5xx 及审片／参考分析 CLI 父超时不得标为无副作用；固定网关 401/403/404/429 的明确拒绝契约不因错误正文读取失败而丢失。诊断不读取或记录错误正文，宿主保持原任务身份和标量白名单。见[审片传输边界](../../deploy/V6_REVIEW_TRANSPORT.md)。

视频生成的实际 CLI 调用必须在 INFO 保留 `updream.generate.invoked`：原 job/request_key、duration/generate_type、原参数文件字节数及 SHA256、按实际顺序的引用图字符串 SHA256 和整个引用数组 SHA256。参数读取最多 1 MiB、引用最多 32 个且每项最多 16 KiB；不输出原参数、提示词、路径、URL 或凭证。只在真实子进程调用返回或超时后记录，调用前后原文件身份和字节必须一致；未启动、文件变化或无法核验不得伪造有效事件。宿主精确匹配原 job、固定事件/字段及格式；不得信任子进程覆盖任务身份。

`updream.generate.invoked` 只证明本地 CLI 调用，不等于供应商受理或完成。验收必须结合原 provider accepted、准确 task/request/job 账本和不可变持久参数逐项核对；超时、unknown、缺失、重复及哈希冲突不能通过。历史缺失证据保持 needs_review，不能补造或为补证据重发已受理请求。详见[生成 CLI 安全证据](../../deploy/V6_GENERATION_WIRE_EVIDENCE.md)。
导演补出已保存产物链接后记录 `assistant.delivery.links` 的有界数量；文字与地址格式修整记录 `assistant.message.formatted`，不得把补充交付误记为内部字段删除。事件仍按原输入和 lease 落账，日志不含下载签名或供应商正文。

生成任务部分失败时，归一化错误不能丢弃本次已成功文件的交付摘要：完成回执保留 video_results/design_results 各最多 100 条 completed 输出的原对象 ID、status、local_path，供导演与本次已保存 assets 取交集。失败状态和明确错误仍保留；未知、拒绝或没有文件的条目不能伪装为成功，禁止为补交付重提生成或扫描历史资产。

沙箱模型桥接保留首次未知结果的固定诊断：transport_stage、白名单 transport_error_type、request_sent、response_bytes 和 http_status。后续被阻止的重试不得覆盖首因；request_sent 只表示开始尝试发送，不证明供应商受理。诊断不含异常正文、请求正文或 URL，经 sandbox_issues 白名单进入宿主 sandbox.agent_failed；用户仍获取明确错误和排查编号。历史缺失的传输阶段不能凭网关完成记录推断。

通用 `exception_chain` 最多三层、每层最多遍历 64 个栈节点并保留 8 个位置，不调用异常 str()，只保留类型、位置、系统/数据库/TLS 数字码及 JSON 位置。模型/CLI 的 `diagnostic` 增加固定 parse_phase、字段类型、HTTP 状态以及最多 64 KiB 前缀的大小/哈希/截断标记，不能输出正文或任意键名；成功路径不计算该哈希。SSE error 仅选取有界 code/type，不保存 message。CLI 宿主重新校验诊断白名单并绑定原身份。网关每个响应最多汇总首个解析故障及次数，未收到终止必须与已知解析故障分清；不能因此改变结算或重放请求。见[跨服务错误诊断复核](../../deploy/ERROR_BOUNDARY_DIAGNOSTICS.md)。

服务巡检必须同时比较预期服务与同角色实际运行实例集合；额外实例、缺少实例、盘点命令失败均明确记录，不能只检查名单内 active 就宣称部署数量正确。盘点命令也须有总期限、输出/数量上限和原异常链；不可据此自动删除或停止未确认的服务。

参考素材上传必须在原任务查询之前保留上传失败证据，查询失败不能覆盖原失败。`provider.asset_upload.failed`、`provider.asset_query.failed`、`provider.asset_receipt.failed` 分别标识提交、原素材查询和回执缺字段；保留有界 HTTP 状态、上游／后端错误码、解析位置、响应前缀摘要及安全原因。子进程投影只接受固定字段，沿用宿主任务身份；不记录原正文、命令或凭证。诊断写入失败不得阻止原名对账。详见[参考图片与上传诊断](../../deploy/REFERENCE_IMAGE_TRANSPORT.md)。
## 子 Agent 的流式进度

导演工作记忆与节拍摘要只展示已提交事实；不承载授权、私有推理或新的历史权威。每个父轮次一份最多 8 KiB 的摘要，原路由隔离，关闭即释放；每轮启动和每次模型请求前在同一短只读快照中核对 active_run、已提交对象引用以及待确认事项、编剧和解析任务，最多十二次有界查询；只读取固定标量和至多两个对象引用，引用变化才在事务外串行下载。当前编剧只按持久指针恢复，立项清空后不得重新猜测历史任务；已完成解析和已确认未派发提示仅在无 active_run 时出现，待派发只取真实选择投影，首次受理后永不从终态重建该提示；任务列表采用协议硬上限，降低创建限额不能隐藏原任务；摘要优先保留各类关键事项与在途解析，总文本按完整行限额并标注省略。禁止从 CLI 未提交工作文件生成记忆或每步恢复全工作区；刷新失败先清空缓存并阻止模型提交。摘要仅在请求尾部临时注入，不进入 checkpoint。详见[上下文迁移](../../deploy/SOURCE_TODOS_CONTEXT.md)。

编剧/分镜输出阶段沿用持久 `turn.progress`，最多每 `CHILD_PROGRESS_INTERVAL_MS` 一条、每步骤 `CHILD_PROGRESS_EVENT_LIMIT` 条。只记录角色、阶段、耗时和可见字节数，不记录私有推理、逐 token 正文或凭证。事件复核原父输入围栏与子操作 task/revision/lease/request；SQL 失败关闭本步骤的后续进度写入并记录一次具体错误，不丢弃已收到的模型结果，不触发模型重试。实际方案完成仍以原结果归档和发布事务为准。

每个子操作输出阶段的 `phase_started_at` 使用首次进度事务的数据库时间，随原事件持久化；
后续有界采样携带相同起点。只在原操作查询增加时间投影，不增加查询、定时写或状态表。
浏览器按 task/revision/stage 区分阶段，不能因新修订文案相同沿用上一轮计时；最近历史
只包含后续采样时亦恢复原起点。该时间仅用于展示，不能决定租约、任务终态或模型重试。

解析的媒体 completed 与业务 input-required 分开呈现：后者无原片事实，已有 active_run
时也保留待补素材提示，优先于已完成历史解析展示。每步只从原媒体唯一键批查读取20字符
以内 a2a_state，不复制来源正文到记忆，不增加SQL次数。前端按持久终态事件/历史显示
“需要补充素材”；取消/失败优先，不把待补结果变成完成解析的通知。

### 导演模型请求前的拒绝

共享代理不能继承启动 Harness 时的会话、输入、工具调用或租约身份。路由核对通过后使用本次输入的 turn_id，入账后的代理转发继续使用账本返回的身份。路由拒绝时不能从未校验的请求头建立归属。工作记忆读取失败与账本拒绝分别记录 context_restore 和 admission 阶段、原因码、HTTP 状态、request_sent=false 和 side_effect_state=none。这里的发送状态只描述当前请求，原模型请求的已完成或未知事实继续由原账本保留。

## 冻结剧本分页

原稿页读取失败必须保留会话、卡片、版本、页码、错误阶段、状态及安全分类。
验收分别核对 503、恢复后读取及原始结构化事件。不得记录正文、存储地址或凭证。

## 子任务进度与媒体归档失败

- 进度写入异常须记录原任务身份、progress 阶段、存储故障类别及本次重试上限 0。事务提交结果无法确定时标记 unknown。派生进度的失败不得成为重新提交模型的依据。
- job.result.prepared 仅说明事务内准备结果。工作区冲突和解析归档缺失须给出错误码、阶段、结果数量和原请求副作用状态。保留原错误，不从发布异常推断供应商是否执行成功。仅允许有界机器码进入原错误码字段，不记录正文、路径、原请求或回执内容。最终结果以提交后的原任务为准。

DSH 对同轮相同无效参数的再次调用，tool.correction.blocked 必须记录
tool_same_input_rejected、input_validation、same_arguments 和 retry_limit=0。
不得记录原参数，不与修改参数后的可纠错次数混用。

### 导演请求和媒体回执的身份错误

导演请求体或追加记忆的输入校验失败时，director.model_body_invalid 记录
director_model_body_invalid、input_validation、HTTP 400 和实际 request_sent，
不包含正文或会话凭证。共享 Relay 仅使用当前已验证请求所确定的身份。
媒体查询返回成功却无法证明原任务状态时，provider.reconciliation 记录
provider_lookup_identity_mismatch、reconciliation、result_count=0，
side_effect_state 为 unknown。保留原账本和下次查询位置，禁止根据冲突内容补写终态。
专项逐条比对故障注入位置、阶段、次数、是否发送及恢复结果，混入其他用例的错误
必须单独追查。

## 异常跨进程传递

进程内记录有界异常链、类型、位置和受控数值。进程间只传递双端白名单校验的结构化摘要。禁止使用子进程提供的身份、重试决定或原始文本补齐父任务。沙箱工具失败按原调用身份关联，进程失败和交付失败分别留证。诊断记录失败不能引发第二次交付。入口拒绝使用固定类别聚合，已准入 HTTP 错误按原请求记状态、阶段和原因。

### 沙箱分轨测量

脚本出错时允许传播 video_start_seconds、video_duration_seconds、audio_start_seconds、audio_duration_seconds 的有界数值和缺失标记。保留原调用身份和失败，不输出完整探测信息、路径或元数据。

### 命令错误投影

script_failure.command_reason 只能是 x264_high_lossless、unknown_encoder、unknown_filter、missing_stream 或 storage_full。numeric_conversion 仅表示本次 ValueError 存在确切数字转换证据。reported_check_failure 可来自任一输出流。三者均不得作为重试、重放或扣款依据。

新下发的 edit_kit.probe 支持显式 count_frames=True。默认只取元数据，按需启用单线程解码计数，返回 decoded_video_frames、pixel_format、audio_sample_rate 与各轨起止所需字段。未知计数为 None，不拿标称帧率或容器时长估算。沿用单进程 20 秒、64 流、64 KiB 元数据读取上限。超时失败不得降级成验收通过。三种 Harness 按同一提示读取具名字段，额外包级核验使用 JSON，避免把附加数据的空列强转成数字。

CLI 的权限和未分类执行失败事件必须沿用抛给上层的 Failure，记录错误码、阶段、退出码、重试和副作用状态。导演原生失败沿用 execution 和 unknown，单列有界原生码及私有诊断写入条数。CLI 私有证据写入失败记录 diagnostic_write_failed 和 diagnostics，不替换业务错误、不授权重试。媒体断言只保留允许的数值指标，枚举按字段分别校验，不接受任意元数据。

MCP 失败终态的 result_count=0 仅表示未向调用方交付工具结果。是否已产生外部副作用仍以 side_effect_state 和原回执为准。验收须分别核对当前调用下的 mcp.start、mcp.end、纠正记录与业务返回。

director.append.unknown 记录子输入和父轮次、错误码、阶段、零重试及未知副作用。区分运输异常 append_transport_failed 和无效回执 invalid_append_receipt，不记录回执正文。turn.end 的 failed_count 按最终状态计算。原模型请求继续独立留痕。

### 搜索验证的诊断边界

检索子进程和 Media Worker 保留 reference.search_outcome，原因 verification_required 仅限视频或专栏搜索。必须核对原阶段、HTTP 状态、固定字段类型与响应摘要。禁止记录验证值、上游正文和请求地址。线上仍按异常审查。受控故障注入限两个明确的测试步骤。

### 导演授权状态的展示边界

导演摘要只给出当前方案、选择和授权状态及下一步所需的内部引用。禁止在发给模型的摘要里要求模型执行数据库检查。用户确认、范围复核、授权消费仍由原流程逐次执行。不得把工作记忆、历史回复或进度描述当作用户授权。

进入对话事件前，导演消息统一排除控制字段、内部观察标签和授权校验旁注。保留用户要做的选择、范围、费用、实际结果、可操作的提示和受保护的交付链接。不能按具体会话、单句回复或题材拦截，也不能屏蔽用户正常讨论技术主题。消息格式化不改动已提交的历史、审批记录、供应商任务或调用次数。

沙箱 DeepSeek 未成功退出时，执行器与宿主两端按有限集合过滤 finish_reason、native_reason 和 native_error_code。逐次执行清空前次诊断，禁止记录原生错误正文、自由标识或凭证，未知类别统一为 unclassified。诊断仅供排障，不改变既有任务状态与自动重试判定。见[执行诊断](../../deploy/SANDBOX_AGENT_ONLY.md)。

### 生成产物下载诊断

生成 CLI 每次下载只上报一条结果。文件原子替换后发出 generation.download_completed，下载异常发出 generation.download_failed。Media Worker 按白名单转发。采集阶段限定为 resolve、connect_send、headers、response、body、file、verify、publish。每次重定向清除上一跳状态。仅记录经验证的公网对端 IP、阶段、错误码、耗时、速率、重定向次数、HTTP 状态和字节数。回收次数只取自宿主任务。缺失长度表示远端未提供可用长度。禁止转发签名链接、正文、异常文本或子进程指定的任务身份。一次下载失败不能推断生成失败，任务终态以原任务回执和媒体发布结果为准。

网关输入预估对照记录原估值、图片调整值、校准值、未加权输入、前缀命中及实际启用标记。只按请求身份关联，禁止输出正文、图片、凭证和前缀摘要。没有可信回执时不得用加权预算或预留量冒充实际输入。

MCP 套接字调用仅在完整结果包通过编码和容量检查后记录宿主执行成功。结果校验失败与执行失败共用原 call_id 和单个 mcp.end。派发前异常记录 mcp.dispatch_failed。禁止将该宿主成功事件解释为客户端确认收取。

监督进程按角色加本机文件锁，原子发布 PID 清单。启动时最多扫描 512 项，单记录最多 4096 字节，仅回收同次系统启动、同 PID 命名空间、角色和文件名相符且父子均已退出的记录。不得据此释放分布式租约或跳过真机验收进程变更检查。

检索模型 Responses 返回顶层或子步骤 `incomplete` 时，保留响应层级与明确的 `incomplete_details.reason` 分类，缺失、格式错误及未识别值分开记录。内部仅转发有界的请求输出上限、已用输出及推理 token 计数。禁止从额度、耗时或回执长度推测截断原因，禁止转发模型文本、推理内容或未识别原值。见[检索回执诊断](../../deploy/ERROR_BOUNDARY_DIAGNOSTICS.md#检索模型未完成回执)。

### 编剧与分镜输出截断

编剧和分镜在 Chat JSON 或 SSE 收到合法终态后若输出不完整，诊断必须区分原请求声明的 max_output_tokens、上游 finish_reason 与实际用量。只有收到合法整数用量才记录 output_tokens 和 reasoning_tokens。SSE 只附加已处理事件数与可见输出字节数。禁止用字节数推算 token、记录推理内容或为了取用量延长终态后的读取。length 不足以证明已耗尽本地配置上限。

已确认剧本交接只使用动作和台词引用示例，禁止同时向模型要求抄写台词。普通分镜、用户偏好、原会话冻结消息与原文校验规则保持独立。终态截断禁止自动补写或重发。

透明图断言区分 zero_alpha_pixels（全透明像素数）、nonzero_alpha_pixels（非透明像素数）和 hidden_rgb_pixels（完全透明但 RGB 非零的像素数）。历史脚本自定义的 rgb_alpha_zero_count 仅原名保留，不猜测含义。内部只收录白名单名称和有界预期值、实测值，继续按原工具调用关联。未要求清除隐藏颜色时，透明边距只核对 alpha，每个可见像素仍须按原要求验证。

裁切、补边、缩放后的像素验收使用成品实际尺寸。跟踪原图点位要按保留区域及几何变换换算，读取前检查横纵下界和上界。已裁掉的点不能直接索引成品或夹到边缘。逐点抽查不能代替全图残点检查。排查越界时以原任务的有界内部诊断为准，不能仅凭行号推断脚本内容。

素材导出真机整包下载失败时，原异常应保留响应头、正文读取或完整性校验阶段及有界数值诊断。不能记录签名 URL、原始响应头或素材内容，不能自动重放导出或以局部分段成功替代整包验收。详见[素材导出](../../deploy/MATERIAL_EXPORTS.md)。

## 生成任务分阶段展示

按[生成卡点和单任务查询](../../deploy/WORKFLOW_OBSERVABILITY.md#生成卡点和单任务查询)发布有限阶段。running 仅表明系统已领取。未确认受理、已受理但暂时查不到进度、已生成待交付必须分开。任务详情、事件与历史只公开可信进度，禁止用耗时拟合百分比、泄露供应商诊断或从阶段推断积分变化。提交结果未知时提示勿重复提交，禁止触发自动重发。

生成进度记录素材、阶段和毫秒起点。同一素材同一连续阶段在百分比变化、切换镜头或失租接管时沿用起点。无状态变化不追加事件。取消意图、终态和单项进度分开，终态优先。内部事件继续按 job_id、request_key、原尝试及诊断编号关联。
