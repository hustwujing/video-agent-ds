# V6 真机过程证据采集

状态：采集器及隔离回归已实现，旧Case未补仪表时仍待核查。本文不宣称全量真机或线上通过。

## 已核查的原始接口

统一runner原先仅从suite stdout中读取自报`acceptance`，只校验SHA格式，没有核对真实日志。现有业务套件多输出最终JSON报告或unittest selector结果；这些只能证明业务断言执行。`shared/telemetry.py`产生JSON生命周期事件；`dsh-worker/mcp.py`输出`mcp.start/end`与operation、部分原身份及错误字段，但并非所有事件具有独立call_id和结果类别，不能推导不存在的证据。部署suite的stdout不会自动包含所有Worker日志。

## 实际采集

- 继续原总墙钟/头尾字节限制和本地进程组清理。每块stdout/stderr字节同时送采集器；完整流计算SHA256、字节与行游标，显示头尾之外的错误仍可被发现。超过4MiB解析预算、128KiB单行、4096个结构化观察或畸形结构化行时记录缺口，不继续无限缓存。超时不代表远端取消，不能自动重提。
- `--process-log PATH`可重复最多31次，加子进程共32源。运行前固定文件inode/device/start_offset及此前128字节指纹；结束后只读新增区间。全部服务文件共4MiB读取预算；轮转、copytruncate、不可读、短读、超限明确不完整。拒绝符号链接及非普通文件，不查DB，不读历史全日志，不发起轮询。记录源索引、路径SHA、inode、游标及实际捕获字节SHA，不把截断片段哈希称为完整文件哈希。
- 每个source只读一次终止边界；边界之后的迟到结果不在本次采集范围。必须由Case先等待自己的交付/清理或明确保留原任务，再结束suite；否则缺失阶段不能算通过。跨实例必须显式提供所有相关日志源；journal需先由运维既有采集落文件，不运行任意journalctl shell命令。
- 白名单保留event、operation、phase、结果类别、原conversation/turn/job/request/execution/trace/call/provider_task身份、数值状态和脱敏公开reason。正文、工具参数、模型推理、任意message/body/text和token不进入采集报告。原始字节只参与哈希。统一runner的持久`output`现在仅保留selector结论，跳过理由省略；实际逐字suite输出不写入新报告。报告以0600写入并拒绝目标符号链接。
- 同时检查结构化error_code/error_type/isError、HTTP>=400、非零子进程exit_code、ERROR/CRITICAL/FATAL级别、失败/拒绝事件，以及文本Traceback/ERROR/AssertionError。不能用扫描无结果声称零错误：源及身份关联不完整仍待核查。

例如在已授权运行环境中执行：

```sh
.venv/bin/python scripts/run_real_machine_cases.py \
  --affected frontend --process-log .data/logs/api.jsonl \
  --process-log .data/logs/director.jsonl \
  --output .data/acceptance/report.json
```

这只是调用格式，必须按Case真实涉及的服务提供日志，不能将示例两个源视作覆盖所有服务。服务日志并发夹杂其他请求时，只按原身份/Case关联；无法归属的错误明确待核查，不擅自归给某个Case也不默默忽略。

## Suite接入契约

保留业务`{"case":selector,"passed":true/false}`输出，另外发出恰好一份`acceptance`。重复验收记录拒绝，不允许后一个PASS覆盖前一条失败。输出记录单行不超过128KiB。

验收source引用改为`{"source_id":"process_output"}`或`service_log_0`等，由runner填入实采SHA、游标、数量、完整性；自报虚构SHA不能通过。`collection_scope`必须明确`isolated_process`或`distributed`，后者还需要原身份和非stdout服务源。

`identities`声明本Case准确的原业务身份。显式case字段或匹配原身份才能关联服务事件；冲突身份不归属。单selector的本地stdout可以绑定该selector，但不能借此把远端覆盖当完整。

每个日志阶段在`process_logs.phase_refs[phase]`提供实际事件的SHA列表，对应观察必须含相同phase。SHA是**原始完整JSON行含换行符**的摘要。不要重新序列化已采集的服务行计算另一份摘要。suite可以在实际进入/完成阶段时输出白名单生命周期事件，但不能在最终成功时补造未观测阶段。

工具路径`calls`除id/name/outcome，还必须包含原身份和`observation_ref`，准确绑定实际operation/结果类别/身份观察；call.id还必须等于实采call_id。任何未审查工具事件或没有终态身份的start均留缺口。未携带结果类别的旧mcp.end不自动猜completed。三个检查`dedicated_tools_first`、`no_duplicate_side_effects`、`original_identity_preserved`都需要实际`case.assertion`观察：operation为对应检查名，outcome=passed，带原身份及有界数值断言数据（例如submit_count/resource_count），并列入`observation_refs`。只有工具名或一句“已检查”不得通过。测试必须在完成真实轨迹/账本断言之后才输出该记录，不能只看最终产物生成它。无Agent的用例仍须提供明确范围及absence_asserted；如果采到mcp/tool事件，not_applicable直接失败。

预期故障必须在catalog policy先声明准确code/phase/max_count（可加min_count，已声明注入默认至少观察1次），以及injection_point和expected_data。一个错误经过不同真实阶段时，可以用expected_data_by_event逐event声明不同的实际数字；必须每个事件都有明确数值，不允许使用空字典豁免。采到错误必须绑定到`errors[].observation_refs`，count等于独立观察数量、reason及data等于实采公开字段；注入点与数据还须匹配预声明。recovery_refs需要指向实际无错误恢复事件。任何无解释实采错误仍失败；缺原因、数据、恢复和归属不能靠最终成功豁免。runner不修改manifest，新增规则由统一catalog生成器负责。

## 验证与边界

本轮使用项目.venv执行acceptance/runner/collector/hooks合同测试，合计58项通过。覆盖真实本机进程和输出pipe、超时、头尾丢弃中间错误、任意分块SHA、日志追加/轮转/copytruncate/符号链接、错误归属、脱敏、伪造SHA拒绝、工具结果/原身份/断言绑定、故障数据与恢复、无hook待核查，以及runner业务成功但实际错误仍失败。

系统python首次执行runner测试因缺pymysql无法导入，已切项目.venv，未因此修改依赖或放宽断言。测试是隔离本机证据采集验证，不是全量真实模型/供应商认证。

当前不能从旧报告恢复已丢失日志、为旧Case回填通过、证明没有未提供的服务源或替代业务身份/外部提交/资源释放断言。缺口保持needs_review；已观察违规则failed并保留缺失原因。旧suite仪表接入和跨实例实际日志收集仍是全量发布门槛。

## 接入前基线（2026-12-15 工作树快照）

入口为 `scripts/run_real_machine_cases.py`，清单由 `scripts/build_real_machine_manifest.py` 生成到 `tests/real_machine_cases.json`。本次定位时共890条，`RM-V6-*`44条；当时以下8个新套件都没有逐selector的过程claim/实际断言hook。当前接入结果见文末，不把基线误当最新状态。现有业务assertion、最终JSON或unittest的ok不补足这些证据；未改成全面通过。

| 新套件 | Case数 | 仍缺的 hook |
| --- | ---: | --- |
| check_v6_storyboard_lifecycle.py | 15 | SQL原任务身份、租约/取消阶段、故障数值和恢复观察引用 |
| check_v6_storyboard_tools.py | 6 | 真实工具调用及返回类别、注入模型的边界声明、原结果重放断言 |
| check_v6_storyboard_migration.py | 3 | 迁移/恢复阶段和实际错误、无Agent适用性证明 |
| check_v6_continuation_execution.py | 6 | 依赖波次/原Take身份、取消后未提交节点、注入供应商故障与恢复 |
| check_generation_cancellation.py | 4 | 原任务和取消事件、资源计数与晚完成不调度断言 |
| check_v6_l0.py | 5 | 实际FFmpeg技术过程、静音/缺文件/不完整检查数值、无语义调用证据 |
| test_v6_storyboard_storage.py | 4 | 真实传输进程及deadline/取消/回收故障事实、原对象身份 |
| test_v6_storyboard_transport.py | 1 | socket中断与原模型账本、重放/降级路径 |

`tests/run_real_upload_edit.py`的真实云端剪辑/图片入口已在manifest要求`agent_required=true`，但最终SQL/文件报告不能替代工具选择与服务日志；仍需真实mcp调用、原请求身份和跨服务游标。`--process-log`只采指定文件本次追加区间，不能凭空提供未配置日志。浏览器stub脚本仍是browser_contract，不借此改成真实Agent验收。

## 可复用直接工具 hook 与真实接入

新增 `scripts/real_machine_hooks.py::DirectToolEvidence`，用于自有隔离进程中直接调用真实工具的Case。它实际执行callable，记录开始、返回类别/数量/revision和原conversation/turn身份；三个review回调必须执行真实断言并返回测得的有界数值，抛异常不能生成成功`case.assertion`。固定填写True或复制最终PASS不是合法使用方式。hook最多32次调用，不收集输入参数或任意返回正文；仅白名单身份、类别与整数进入输出。

新增 `tool_routing.mode=direct_tools`与既有agent复用调用/返回/观察hash校验，但永远不能满足`agent_required=true`。这明确表示实际直接工具调用，不能宣称LLM选择了正确工具。父runner独立捕获完整本次进程字节并计算SHA，hook只引用`source_id=process_output`；任何额外真实错误、缺失start/end、缺断言、截断、子进程非零退出仍阻断。hook输出的`passed`只表示已执行Case正文的断言，fixture清理及全过程放行仍由runner最终判断。

已实际接入既有 `RM-V4-PREVIEW-004` / `PreviewTools.test_inventory_keeps_frozen_previews_after_card_archival`，保留原图片归档引用断言并新增V6真实WAV干声。Case执行真实隔离MySQL、gate-resolve CLI、冻结上传子进程和对象字节读取，不调用LLM、付费供应商或生产BOSS。过程证明如下：

1. 用`evidence.call('ask_user', ...)`调用真正的工具，返回卡片必须是pending，媒体必须为image+audio，记录真实数量和revision。
2. 在SQL归档前后分别验证两个真实对象仍被引用；不删业务原件。
3. `dedicated_tools_first`核对实际调用记录只有ask_user；`no_duplicate_side_effects`用有界SQL包括已归档卡片核对仅一张卡、零provider attempt；`original_identity_preserved`核对原conversation/turn/gate/revision以及图片/音频的真实hash和存储字节。
4. 所有断言事件引用由实际输出字节计算，runner再次独立绑定；其他未接hook的Case仍needs_review。

可参照该Case调用方式复用helper。故障Case不能只加此正常路径hook：必须先在manifest声明准确code/phase/injection_point/expected_data与次数，再绑定真实故障观察和真实恢复断言；helper目前不会替调用者生成或豁免预期错误。分布式Case不能把该隔离进程helper当作跨服务日志采集。

采集器同时修复unittest未换行的`test_name (...) ... `前缀遮住首条结构化日志的问题：只识别严格测试前缀并解析真实JSON后缀，观察SHA仍覆盖原始整行；不丢开场错误。回归新增此前缀错误、失败回调、缺断言、敏感返回、不合法计数、真实额外错误、direct_tools不能冒充Agent等测试。


## V6 已接入的真实依赖案例

本轮已为上述8套件的全部49个当前真实依赖Case接入实际入口hook；相较最初44条，新增了完整修订替换、原响应检查点、结果存储恢复与缺对象日志等案例。`tests/v6_process_hooks.py`、`v6_lifecycle_hooks.py`、`v6_generation_hooks.py`、`v6_boundary_hooks.py`、`v6_migration_hooks.py`分别执行原有业务方法并保留原断言，再核验本次实际调用轨迹、SQL身份/提交计数或真实对象/HTTP事实。不会用最终ok替代工具结果类别。

| 套件 | 当前Case数 | 实际证据 |
| --- | ---: | --- |
| 分镜工具 | 9 | 真SQL/CLI/对象摘要；注入模型响应，原请求重放和完整修订归档；真实工具中间拒绝与终态错误均逐条审查 |
| 分镜生命周期 | 16 | 两连接竞争、fencing、原操作/修订唯一性、请求预算、迟到回执与取消，SQL查询有界 |
| 连续生成 | 6 | 真FFmpeg/SQL/执行器；外部供应商和上传注入；准确原Take、依赖提交顺序、接管不重发 |
| 生成取消 | 4 | 原B晚完成不提交A，真实SQL快照及EXPLAIN、原请求缺失不能新建，保留原记录 |
| L0技术检查 | 5 | 真FFmpeg技术结果、原视频字节不变、静音/黑屏/缺文件/不完整结果，无语义通过主张 |
| 对象传输 | 5 | 真短命子进程、本地HTTP慢流/取消/退出、内容寻址对象、损坏和不存在对象 |
| 迁移与恢复 | 3 | 真实自有隔离MySQL的离线DDL/备份/恢复、原账号/会话身份、失败前无额外表 |
| socket取消 | 1 | 真loopback HTTP POST、实际请求ID、阻塞响应头取消、单POST和原unknown事实；模型ledger明确注入 |

每个实际故障的策略在`tests/v6_acceptance_policies.py`预声明，由统一manifest生成器按selector加载。保持原Failure的phase；例如对象存储OperationError原phase为storyboard，无Failure的进程中断为storage，不为了通过而把全部错误改成同一阶段。`assertLogs`使用`observed_logs`保留原日志断言并转交原record，真实stderr不再写入被丢弃的StringIO；原始正文不落盘。

多Case共用suite时，runner将已登记selector及其实际原身份投影为case_scopes。另一Case的错误只有明确selector且全部身份匹配该scope，才不算本Case未归属错误；任意case标签、未登记案例、冲突身份和清理期间错误仍阻止通过。额外纯mock测试不能混入只登记真实socket案例的运行范围；应由manifest准确选择测试类，不删日志规避。

当前隔离报告按suite保存于`.data/source-migration/*-hooks.json`，均为0600且仅有白名单观察。分镜9、生命周期16、取消4、L05、存储5、迁移3、连续生成6及socket1，共49项全部通过实际业务与过程审查。socket的manifest现在准确限定StoryboardSocketCancellation类，普通unittest全7项传输回归仍保留。所有当前V6预声明策略与最终manifest一致。此结果只覆盖表中真实依赖和显式注入边界，不宣称生产系统、云端可用性或全量旧Case已通过。汇总为`.data/source-migration/v6-process-summary.json`。

## HTTP容量聚合的精确分类

采集器只对准确的`http.admission.rejected`、合法的429/503计数及既有容量原因枚举规范化。category限read/resource/control/write/submit/login/register/sse；reason限upload_capacity/control_reserve/request_capacity/ordinary_capacity/rate_disabled/rate/resource_connections。status最多2类、reason最多56项、正整数总和相等、窗口大于0且不超过3600秒。数据提取真实rejected_total/429/503、各category/reason计数与window_ms；只有单状态才给http_status。

规范化code为http_admission_rejected、phase为admission、观察分类injection_point为http_admission_backpressure。该分类只是识别本次真实容量拒绝，不能代替Case的任务完成、后续放行、零transport error及恢复断言。未知原因（包括数据库/Redis故障）、500、形状缺失或数字不一致仍保留错误观察，不按正常容量放行。跨API/Worker多源身份归属及distributed完整claim仍须由容量Case提供，不能用隔离进程helper冒充全链路覆盖。


队列拒绝还需严格请求配对：只有`admission.rejected`的dialogue/queue_count_or_age、实际total/limit，与相同32hex trace_id和request_id的完整POST消息路由`http.server.end`503相符，才将两条真实观察规范化为queue_admission_rejected/admission/queue_admission_backpressure。两条记录互带related_observation_ref原始行SHA；数值各来自自身事件（admission的total/limit、HTTP的status）。跨文件反向读取可配对；缺配对、重复身份、其他路由、响应未完成或客户端断开保留缺口/错误，不概括放行503。容量套件仍需独立提供真实任务完成和后续准入证据。

现存容量会话可通过 `scripts/run_real_machine_cases.py::verify_recorded_session(case, claim, log_paths, owned_root=..., execution_id=...)` 独立复核。调用者按原顺序提供两份 API、executor 0/1/2、capacity-events 共六份日志；接口不读取原 collection JSON，只重读 owned_root/原执行身份目录的普通文件，拒绝符号链接、路径越界、重复文件、错误顺序和读取期间变更。总读取上限 4MiB，逐源重新计算原字节 SHA 并规范化观察。返回 business_execution_verified=False，表示这是原执行的独立过程复核，不是重跑或伪造业务退出码。1000 预检会话 828b202bd29d 六源 144402 字节全部 SHA 一致，156 项明确反压与38项工具事件复核通过；这不替代十万到达容量报告。

## 发布前浏览器回归发现的设施顺序错误

2026-12-15 非付费浏览器组的六个套件均业务退出成功，但统一采集器准确拒绝了 `run_v4_browser_e2e.py`：首张卡片在自有 Redis 启动前创建，真实产生一条 `redis.turn_ready.event_publish_failed`。该错误没有被列为预期故障，也没有用最终成功覆盖；原报告保留在私有 `.data/source-migration/v6-nonpaid-coverage/frontend-run_v4_browser_e2e-process.json`。

修复仅调整测试设施顺序：先启动随机 loopback 端口的独占 Redis，在十秒启动预算内确认可连接且服务 PID 等于本次子进程 PID，再创建会发布事件的首张卡片。连接和读取各一秒超时，临时探测连接及原全部子进程继续在异常路径回收。登录、冻结预览 GET/HEAD/Range、刷新与选择接续、任意附件、真实编译修改、确认恢复、其他 owner 拒绝、零媒体任务和零付费提交断言全部保留。

精确重跑用时 120.7 秒，五段接续和六项浏览器检查通过，付费提交为零，自有进程全部退出；采集器观察错误从一条降为零，结果单独保存到 `frontend-run_v4_browser_e2e-fixed-process.json`。旧 Case 尚未接入完整过程 hook，因此最终仍为 `needs_review`，缺失日志阶段及工具身份没有被放行。隔离浏览器／本地对象服务的通过不代表线上或真实云模型通过。

后续将基础浏览器的十一份脚本逐份独立执行、扩展五项原 `REAL_CASE` 输出准确映射为业务结果，并用真实 unittest 回调补齐 CSP 方法的输出后，27 项均具有逐 selector 业务证据。精确采集同时发现 CSP 夹具的两条 `priority.refresh_failed`：原隔离 SQL 夹具清空 Redis 地址，而真实 TestClient 启动了优先级刷新线程。`check_preview_csp.py` 现为每个测试创建随机 loopback Redis，五秒内验证 PING 与本次 PID，连接/读取各 0.2 秒；API 退出并断言刷新线程结束后，才回收 Redis 进程组。保留全部真实 Nginx/Chromium、默认与自定义 BOSS origin、允许/禁止域和静态响应头断言，没有 mock 后台生命周期或声明错误为预期。

CSP 两项针对性重跑业务通过、采集错误为零，原失败与修复报告分别保留为 `frontend-selector-RM-PREVIEW-CSP-002-process.json` 和 `frontend-check_preview_csp-fixed-process.json`。当前浏览器组 27 项业务证据完整，但过程 hook 缺口仍使全部 27 项为 `needs_review`；汇总 `frontend-final-summary.json` 明确区分这两层结论。
