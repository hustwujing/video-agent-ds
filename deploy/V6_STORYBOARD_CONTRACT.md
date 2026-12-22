# V6 分镜子 Agent 契约

实施中；本文不是发布或容量达标证明。整体进度见 [V6 迁移](V6_SOURCE_MIGRATION.md)。

## 权威和职责

前端统一展示「主导演」「分镜师」「剪辑师」：分镜师对应本契约的子 Agent，剪辑师对应沙箱剪辑 Agent。分镜进度沿用事务内的 `turn.progress` 事件和原历史恢复；剪辑任务沿用原任务卡和公开执行通报。名称只标识执行角色，不引入独立聊天入口、查询或调度状态。发布验收核对工具展示、进度、对话署名和刷新恢复，静态资源与 V6 一并发布到新的不可变目录。

`dsh-worker/storyboard.py` 编排一个有界步骤，`shared/storyboards.py` 持有 SQL 状态，`shared/storyboard_transport.py` 发出唯一模型请求，`core/storyboard_director.py` 只处理协议与方案结构。子 Agent 无执行工具、数据库凭证和对话发送通道。问题交给主导演，由主导演利用已有上下文回答，确需用户决定时才发交互卡。

模型请求明确携带 `response_format={"type":"json_object"}`，与单一JSON协议一致；仍须本地结构校验。供应商拒绝该参数时按原HTTP错误明确结束，禁止自动移除约束后重发。真实修订曾返回多余右括号，此失败原请求及原响应继续保留，不通过截断JSON或新请求改写原失败事实。

任务保存 `task_id/revision/status/session_ref`；操作唯一身份为 `input_id/call_key`，修订唯一为 `task_id/revision`。上下文和结果放不可变对象存储，SQL 保存大小、SHA 和引用。`get` 不列举历史，不发模型请求；等待用户没有轮询器、专用执行线程或新队列。

模型产物中的声音、字幕、试拍和原片参考开关必须是 JSON 布尔值；字符串、数字或 null 明确拒绝，不将字符串 `"false"` 转为开启。要求原片参考却没有原片时，报告具体镜头及缺口，不静默丢弃要求。错误响应仍按已完成的原模型请求结算，不能以校验失败为由自动重发。

主导演通过 task_id＋storyboard_revision 注入完整方案。对象在事务外读取和验证，发布 workspace 时再次核对原任务修订、父租约、取消与 workspace CAS；原有素材引用、创作确认和付费范围同步不变。模型不能声明免除人工脚本修改预算，只有服务端取得的准确分镜产物可直接整体编译。

## 状态转换和副作用

操作独立持久化 `side_effect_state` 和有界脱敏 `failure`，前者保存模型事实，后者保留 code/message/phase/guidance/retryable/side_effect_state。首次失败、相同调用重读和 get 必须返回相同原因与副作用事实；模型完成但协议、存储或发布失败不能降为 none。字段在 V6 新表首次创建时一次落地，没有线上旧分镜表兼容分支。

取消沿用父导演既有控制观察器，分镜 HTTP 的本地线程每 100ms 检查内存信号并关闭正在等待的 socket，不新增 SQL 轮询；连接建立沿用 DSH_PROXY_CONNECT_SECONDS 的上限，总请求仍受 STORYBOARD_STEP_SECONDS 限制。发送前取消记 none，发送后未获完整回执记 unknown；两者均禁止发布方案并保留原操作。同步模型没有远端取消／查询接口，不能承诺停费或伪造持续查询进度。模型已完成时保留 completed，取消阻止向当前方案推进。

恢复现在按原 model_request_id 唯一键核查已经结束的模型事实：模型 completed 但步骤结果未保存，保留 completed 副作用并明确报告 `storyboard_original_response_missing`；不能降为未发送或自动重发。原工作者仍有迟到成功结果时，可以补充原操作引用，但不能改变当前任务、轮次或启动后续步骤；新有效租约下显式 get 核实原版本与引用后才可取回。原工作者保存了取消／失败证据却无法发布状态时，新有效读取会收敛 working 为该原失败／unknown，避免一直展示执行中。

原始可见响应检查点：模型返回后、协议解析之前，将可见 content 与 task/revision/model_request_id 保存为不可变对象，原操作新增 `response_ref`；不保存模型思考过程。SQL 只保存有界引用，不保存模型正文。原输入已经通过 `input_ref` 固定。解析、结果归档或进程退出后，显式 get 可读取这两个原对象，重新完成本地解析与发布，不预留或请求第二次模型。已确定的协议错误只返回原错误，不反复解析；取消／新修订仍阻止发布，迟到检查点只能补原操作事实。

该检查点不能承诺同步模型不提供的重取能力：响应尚未持久化就断电，或第一次对象写入失败且没有已保存引用时，返回原请求 completed/unknown 的真实事实及 `storyboard_original_response_missing`，不自动重发。持久引用存在而 BOSS 暂不可读时保留引用，后续只读同一对象；不能把存储错误降为未提交。检查点写入和恢复均为原操作唯一键定位，至多一行，无后台轮询和逐镜查库。SQL 表尚未上线，最终 DDL 一次新增该列，无在线兼容分支；对象盘点同步覆盖 response_ref。

- `create/reply/revise`：父会话围栏→读取原操作／准确修订→事务外准备消息和不可变输入→重新围栏及预算预留→现有宿主全局模型账本准入→原操作 started→唯一 HTTPS 请求→校验及保存结果→原租约下原子发布操作、任务和进度事件。
- 已完成的相同输入＋参数只读取原结果。修订使用 expected_revision CAS，同一版本两个回复只有一个受理。取消和租约丢失不能发布新任务状态。
- 模型超时、部分发送、未确认响应为 unknown；不自动重发、切模型或用新参数绕过。明确拒绝与已结束但内容不完整分别记录 none／completed，后者不能被当成未提交重试。
- 输入已保存但进程退出：新租约下显式 `get` 可将尚未 started 的操作记为 `storyboard_interrupted_before_send`；started 无完整回执记为 unknown。旧 Worker 此后不能通过 started／publish 围栏。
- 迟到结果只写原 task/revision/lease 操作。unknown 可补充原 completed 证据，但不会自动改变当前任务。显式 get 校验准确对象与原回执后，在新父租约下接纳结果；错误修订、取消、已变更任务均拒绝。
- 宿主模型准入与 child started 之间进程退出可能保留未确认的宿主请求。继续遵守原账本占位到期及禁止原输入盲重放规则，不通过清零额度消除未知记录。
- 已知失败可在用户明确补充／修改后发起新修订；预算不退款。unknown 不允许修改，须核对原请求。错误记录包含任务、修订、原模型请求、具体错误码和有界数值；日志不得带完整消息或凭证。

## 查询、锁和资源边界

| 路径 | 精确定位／索引 | 应用读取边界 |
| --- | --- | --- |
| 父围栏 | conversations 业务唯一键；turns 原输入唯一键 | 各 1 行，复用父 workspace/session_id |
| 重复调用 | uk_storyboard_operation(input_id,call_key) | 1 行 |
| 任务及修订 | uk_storyboard_task(task_id)／uk_storyboard_revision(task_id,revision) | 各 1 行，附会话权限条件 |
| 创建上限 | idx_storyboard_conversation(conversation_id,is_deleted,id) | STORYBOARD_TASK_LIMIT 行，默认 8，最大 32 |
| 参考附件 | assets 业务唯一键有界 IN，并校验 conversation | 一次最多 4 个 ID；workspace 引用复用父行 |
| 归档 | 两表 conversation/is_deleted/id 索引 | 复用对话删除批量游标 |
| 存储盘点 | 两表原有盘点主键游标 | 只报告，保留归档引用，不删除对象 |

围栏与发布锁序为父会话→任务／原操作；会话锁串行化同对话操作。模型账本仍按其原全局容量→会话→输入锁序独立事务执行，子 Agent 不持会话锁进入模型准入。远程模型、图片解析和对象存储均在 SQL 事务之外。没有 JOIN、逐镜 SQL 或等待用户的 SQL 轮询。

预算为每对话任务数、每任务模型步骤数、累计输入字节＋最大输出 token 的保守预留、累计模型秒数、单次请求／响应／对象字节。输入、参考图及输出超限拒绝，禁止无声截断整份方案。参考图只允许当前对话附件／工作区引用，最多 4 张，每张原件 8 MiB，解析在既有受限进程执行。全局宿主模型账本继续约束所有实例，不能用独立子 Agent 配额放大上游并发。

对象传输通过 `shared/storyboard_storage.py` 的受控宿主子进程进行，每次至多 8 MiB，单次默认 30 秒、无 SDK 重试或 multipart 线程。读取核对大小、原 ETag／SHA，写入为内容寻址单次 PUT；慢速滴流也由父进程总时限回收。取消和租约丢失回收进程组，Linux 父进程死亡信号防止孤儿传输。子进程只有存储配置，不带 SQL／模型凭证；地址空间 512 MiB、文件 8 MiB、128 个描述符。每个已准入导演步骤最多一个顺序传输进程，不增加准入槽位。

整个分镜工具共享 `DSH_TOOL_TIMEOUT_SECONDS - 15` 的截止时间，协议 CLI、图片解析、传输均检查同一期限。模型准入前须剩余 STEP_SECONDS＋STORAGE_SECONDS＋105 秒，分别覆盖模型、结果归档、两次最多 45 秒的协议处理及发布余量；不足在预留／请求前明确拒绝，不能到外层超时后继续调用模型。启动校验要求 DSH 工具时限覆盖模型、两次存储和 150 秒处理余量。错误日志含阶段、原因、对象摘要、耗时和期限，不含正文或凭证。

上述索引／边界是设计要求，尚需逐条真实 EXPLAIN、历史／旧快照数据分布、多连接压力、真实网关及十万 HTTP 到达验证后发布；单元通过不构成容量证据。

## 离线切换和数据保留

`scripts/migrate_storyboards.py` 只在 `maintenance.offline` 下执行；先预校验全部已存在结构，再创建两张最终表，并将 `discovery_model_attempts` 原任务与 capability 两列注释更新为含参考分析的最终声明，列类型、索引与原值不变。仅接受这两处已知旧注释差异；重复执行仍检查完整结构，其他漂移在持久 DDL 前拒绝。备份后校验原表全部原列的行数和摘要，空隔离库恢复须包含审计时间、JSON 引用、触发器和业务记录。隔离迁移、结构漂移拒绝和空库恢复三项回归通过，不能代替实际发布前备份。

没有旧子 Agent 协议、兼容表或双写分支。对话软删除同步归档分镜记录，存储盘点继续保留原上下文／输入／结果引用。失败保持停服并保留备份；不得靠 Git 回退假装撤销 DDL。

## 针对性验证

- `check_v6_storyboard_lifecycle`：真实隔离 MySQL，并发重复／CAS、取消／旧租约、预算回滚、越权、进程退出及原结果显式恢复。
- `check_v6_storyboard_tools`：真实 SQL、受限 CLI、对象文件和方案编译；模型响应明确注入，不冒称真实上游。
- `check_v6_storyboard_migration`：新增结构、重复执行、漂移先拒绝、空隔离库备份恢复。
- `test_v6_storyboard_protocol`／`test_v6_storyboard_transport`：协议边界及注入 HTTP／断线故障；不是云端网关实测。
- `test_v6_storyboard_storage`：实际子进程、不可变文件校验、超大引用拒绝，以及本机 HTTP 慢速滴流、取消后的连接回收；HTTP 服务明确替代 BOSS，不是云端存储实测。

最终结果和未完成项记录在整体迁移报告，不沿用 V5 通过数。

### 分镜参考图兼容发布

创建时按顺序接受最多四张图，每项只填 `asset_id` 或 `path`，分别来自 asset_list 的 id 和 workspace_list 的 path。每张须为非空图片且不超过 8 MiB。错误项按从零开始的下标定位。发布前验证混合来源、跨会话拒绝和非法字段在调用前被拒绝。按部署清单备份配置、核查任务并逐台排空和重启 DSH Worker，核对声明与日志。无需迁移表或重建索引。回滚时恢复前一版本的声明、提示与校验代码并依次重启，不重放已有任务。

## 已确认剧本的分镜指令及截断诊断

原编剧交接在普通分镜范例之后追加引用规则，示例要求填写台词原文，交接规则却要求台词数组为空。新建且持有宿主冻结剧本快照的分镜只加载交接指令，按引用填充原文，保留时长、镜头上限、声画与站位要求。普通分镜继续使用原手册。已持久化的消息继续随原会话使用。用户的创作偏好仍独立注入。脚本来源、动作与对白完整性、创作确认和实际方案绑定均由原校验器判定。

编剧和分镜 Chat 的 JSON、SSE 终态失败日志增加 finish_reason 与实际请求声明的 max_output_tokens。仅采集已读取帧或同次 JSON 中的非负有界整数 completion_tokens 和 completion_tokens_details.reasoning_tokens，分别记作 output_tokens 和 reasoning_tokens。流式诊断同时记录 stream_events 和 visible_bytes。终态后不继续拉取用量，字段缺失代表没有证据。HTTP 200 且 length 保持原请求 completed、业务失败、禁止自动重发。

通过 test_script_handoff、test_v6_storyboard_transport、test_child_stream_socket、check_script_handoff 和相邻编剧、分镜工具套件验证。线上以独立的 RM-V6-LIVE-WRITER_STORYBOARD-001 检查从原稿确认到方案绑定的工具与过程证据。单次成功不能证明上游不再截断。

影响 DSH Worker 和分镜协议子进程。每次新增固定数量的计数，无新查询、外部请求、线程、租约、表或配置变化。请求字节、任务预算、响应字节、并发准入和取消路径不变。发布前核对有效任务和请求账本，备份配置和变更文件，检查数据库兼容与 Nginx。全部导演实例统一更新，核验实例配置、服务、原操作及清理。回滚同步恢复原指令与传输模块并重启相同实例，保留原请求身份，不重放任务。
