# 全链路交接契约审查（2026-12-12）

> 2026-12-12 后续复核更正：第 17 项“已统一双端 input_files/require_input”的结论不成立。新增接口只落在本地副本，实际上传的云端 helper 缺少接口；13:16 的真实阶段任务以 AttributeError 失败，当前共享阶段报告为 failed（9/10）。早先全量报告的成功不能覆盖后续代码，且共享报告路径被后续执行覆盖，不能作为当前版本通过证据。根因、修复和新验收见 [云端工具包与测试收尾修复](EDIT_KIT_FIXTURE_REPAIR.md)。

## 结论

按“一个执行主体把工作或状态交给另一个执行主体”的口径，当前线上链路共有 **20 类交接**。本轮逐类核对了生产者、持久化权威、消费者、必填参数、幂等键、租约/版本 fence、失败和迟到结果的处理，以及用户和上游能看到的终态。

本轮没有按用户、会话、任务、模板、角色或某条错误文本做分支。发现并修复以下通用问题：

1. 自定义剪辑脚本的公共 helper 契约与导演可生成的调用形式不一致：远端 `edit_kit.progress` 原来只接受一种参数形式，且缺少可靠的授权输入选择 API。现同时支持消息式和 `0..1 + 消息` 式进度，提供 `input_files/require_input`，导演说明和真机阶段矩阵使用同一契约。
2. 媒体调度改成两级投影后，两条真实 SQL 用例仍只插入 `media_jobs`，没有建立 `media_job_queue`/owner 使用量投影，因而没有真正测试当前领取协议。用例已改为通过生产投影函数建立状态，并在事务内整体回滚，测试数据不进入线上。
3. SSE 配额事务原先按 `conversation → owner → shard` 锁定，并在持锁事务中动态创建 quota 行；多 API 同时建连可形成 MySQL 1213 死锁。现在动态 key 各自在无其他锁的短事务中确保存在，所有 admission/release/reap 统一按 `shard（排序）→ owner（排序）→ conversation（排序）` 加锁；分片满时检查其他固定分片，全部满才返回集群满。没有用数据库重试掩盖冲突。
4. 媒体排队超时路径原来先锁 `media_job`，写失败事件时再锁 `conversation`；取消路径相反。超时路径现在对 conversation 使用 `FOR UPDATE SKIP LOCKED`：conversation 正忙就整笔不改、下轮再退队，不形成相互等待。
5. 沙箱准备重试在回排进度事件时原来也是 `media_job → conversation`。两段恢复事务现都统一为 `conversation → media_job → sandbox_agent_job/allocation`，取消、完成和恢复使用同一父到子锁序。
6. 对话删除终结原来可能在持有 deletion job 时更新 conversation；现改为持久 `finalizing` 两阶段，先提交 deletion job 进度，再在不持 job 锁时幂等更新 conversation，最后幂等标记 done。任一步崩溃都可继续。
7. 素材清理原来可能先改 usage 再更新 ref，而正常释放是 ref→usage；现统一先锁引用行，再按 `(item_id,item_version)` 排序更新 usage，避免多素材任务之间交叉等待。
8. 线上重复执行最终迁移时，迁移后指纹校验把会按设计重建且 mtime 会变化的派生投影也当成业务权威逐字节比较，导致结构与投影已经验证通过后仍拒绝发布。现明确分成两层：业务权威表保留原列逐行摘要且必须完全不变；派生投影由 `verify` 对照权威计数、队首、workspace、SSE 和引用不变量验证。
9. `check_task_contract.py` 的真实 SQL fixture 直接硬删 task refs，并漏掉媒体回排 turn 继承的引用，污染了测试数据库的 usage 投影。测试清理现先调用生产 `ref→usage` 释放路径处理该 conversation 的全部 task/conversation refs，再删除隔离 fixture。部署后审计确认并软释放 22 条父对象已完全不存在的测试 ref，重算 2 个受影响版本；复审为 0 error、0 warning。

除上述问题外，没有发现会把下游失败误提交为成功、允许失租约 Worker 覆盖终态、重复扣费提交、把新素材版本替换旧任务引用，或依赖同机共享文件的缺口。

## 逐项审查

| # | 交接 | 参数与持久化权威 | fence、失败与回传结论 |
|---:|---|---|---|
| 1 | 浏览器/API → 用户消息 turn | `conversation_id + request_id + source + payload`；`turns` 和 `conversation_events` 同事务落库 | 账号归属在入队前校验；`conversation_id,dedupe_key` 去重且同 key 异参拒绝；限额失败为 429/503，任务未落库。通过。 |
| 2 | API turn → 导演调度投影 | `turn_id, owner_id, sequence_id, queue_class, deadline`；`turns` 是业务权威，`director_*_queue` 是可重建调度投影 | 入队、事件、投影、素材引用在同事务；Redis 只唤醒且在 commit 后发布。投影计数下溢会回滚。通过。 |
| 3 | 导演投影 → 任一 DSH Worker | `conversation_id, head_turn_id, lease_token, lease_until` | owner 公平、同对话 FIFO、全局/账号并发在加锁事务内更新；领取同时 fenced `conversations`、`turns` 和投影；过期租约回队。通过。 |
| 4 | DSH Worker → 原生 Harness 会话 | `session_id + route lease + workspace`；进程内路由只服务当前租约 | 每个会话绑定 route token；旧路由调用拒绝；关闭只关闭会话，不关闭共享 Harness；Harness 异常由 supervisor 拉起。通过。 |
| 5 | Harness → checkpoint → 新 DSH Worker | checkpoint 是对象存储清单，`conversations.checkpoint` 只在完整 `turn/end` 后更新 | 保存 checkpoint、turn 终态、释放租约和推进队列同事务；恢复先关闭本地同名残留，再按对象哈希复原；不保存实例路径。通过。 |
| 6 | 导演 → 用户确认卡 | `approval_id, run_id, phase, scope(workspace hash + shot_ids)`；`approvals` + `approval.required` | 相同 scope 去重；计划修改使旧卡失效；素材版本引用随 approval 持有。失败不会消耗确认卡。通过。 |
| 7 | 用户确认 → approval turn | `approval_id + approved/declined`；确认状态、事件、回排 turn 同事务 | 只允许 pending→终态；重复相同决定幂等，冲突决定 409；回排 turn 链接原 root turn。通过。 |
| 8 | DSH 工具 → media job | `kind, run_id, args, dedupe fingerprint, turn lease`；`media_jobs` 为权威 | 提交前再次验证 turn/conversation lease、审批 scope、输入归属和队列限额；job、调度投影、素材引用、事件同事务。通过。 |
| 9 | media job → 媒体调度投影 | `job_id, owner_id, category, phase_class, resource, next_at, deadline` | `media_job_queue` 与 owner/global/resource 投影统一更新；本轮修复真实 SQL 测试，使超时、暂停、恢复均走当前投影协议。通过。 |
| 10 | 媒体投影 → 任一 edit/media Worker | `job_id + lease + lease_until`；`media_jobs` 终态必须持当前 lease | 首次领取和 continuation 分开；暂停保留活动计数，过期 lease 恢复但不重复 admission；所有终态更新再次校验 lease。通过。 |
| 11 | 对象存储 workspace → Worker/CLI | `draft_workspace` 中的相对路径、对象哈希、大小；临时目录仅为本次执行视图 | hydrate 校验对象，工作区路径必须在 manifest；跨 Worker 不使用上一个进程路径；失败不覆盖当前可见 workspace。通过。 |
| 12 | 生成 Worker → 外部生成服务 | `job_id + kind + item_id + tier` 派生 64 字节幂等 key；`provider_attempts` 保存请求状态、task_id、账单回执 | 提交前写 `submitting`；未知副作用禁止重提；迟到 acceptance 可补录原 task_id，但不能降级终态、覆盖最终账单或推进当前 job。通过。 |
| 13 | 外部生成服务 → 产物回收 | 已受理 `task_id`、project、item；结果写 workspace 后再发布 manifest | accepted/unknown 只查询原任务；回收失败有限重试；已有产物可保留；终态失败携带结构化 `code/phase/retryable/side_effect_state` 回上游。通过。 |
| 14 | agent_edit → 沙箱分配 | `job_id + allocation_token + attempt_no + sandbox_id + deadline`；allocation attempt 是创建权威 | 创建结果不确定时先 inventory 对账，不盲建第二个；pre-connect 才有限重试；超时按 attempt 回收，allocation 与 job lease 分离。通过。 |
| 15 | 沙箱 → 模型网关 | `job_id.execution_id.secret` capability，绑定 harness/model/revision/deadline | capability 只存哈希；网关按 execution、revision、模型和预算核验；任务取消/终态撤权；旧 execution 不得获得新授权。通过。 |
| 16 | 沙箱事件/receipt → Worker | 事件 `sequence + revision`，receipt `execution_id + revision + artifacts/task_result` | SQL cursor 要求连续序号，重复跳过、缺口拒绝；receipt 必须匹配当前 execution/revision；声明文件、哈希、大小、任务回执独立验收。失败结构化返回 media 层。通过。 |
| 17 | 自定义 edit_script → 远端剪辑沙箱 | 授权输入索引、代码、输出目标、预期文件、timeout；不允许猜 cwd/全盘 glob | 本轮统一 `edit_kit` 双端 API，加入 `require_input`；进度兼容常见调用形式；失败脚本不发布半成品，错误经 `media_failure` 转为公共错误，最终失败才展示。通过。 |
| 18 | media 终态 → 资产/事件/导演回排 | job result、workspace manifest、assets、`job.*` 事件、`media:<job_id>` turn | job 终态、workspace CAS、资产、事件、素材引用移交和回排 turn 同事务；dedupe 防重复回排；`continue_after=false` 仅成功时抑制接续，失败仍回导演说明。通过。 |
| 19 | 素材发布 → MySQL 投影 → Milvus | immutable item version、release revision、doc hash/count/checksum；MySQL 为权威，Milvus collection 为可替换投影 | indexer SQL lease；候选 collection 唯一且发布前核对数量/校验和/样本，再原子切换；旧 leader 的迟到 RPC 不能改变 SQL 指定 collection。错误使索引进入可观测 error/rebuild 状态。通过。 |
| 20 | MySQL 事件 → Redis → SSE/浏览器 | `conversation_id + seq`；MySQL `conversation_events` 是唯一历史权威 | Redis 只做 commit 后唤醒/活动缓存；丢通知由有上限的 SQL 游标补读；SSE quota 统一锁序且不靠死锁重试，跨 API 实例可恢复，60 秒左右重连重新鉴权；相同 progress 内容服务端和前端均去重。通过。 |

## 横切交接规则

- **取消**：queued 任务在同事务释放投影和素材引用；running 任务只设置取消请求，由当前持 lease Worker 对账外部副作用后终结。外部生成服务没有取消接口时仍查询已受理任务，避免重复扣费或丢产物。
- **清理**：沙箱任务的业务终态与远端资源清理解耦；业务结果可先交付，`cleanup` 持久阶段继续重试，成功后才释放 sandbox resource 投影。
- **错误方向**：下游内部异常先转换为固定结构的 `Failure`；媒体终态把公共错误写入 job result 和 media follow-up，导演只负责用用户语言说明，不能把内部 stderr、路径、字段名或脚本中间失败直接展示。
- **同类型服务**：所有额度通过集群总量/部署数向下取整；无实例编号、无实例特有阈值、无共享本地文件。身份 token 仅用于一次租约或一次 indexer leader 任期，不是部署配置身份。
- **素材 X/Y 语义**：任务引用 `item_id + item_version`；新发布 Y 不改变正在运行或恢复中的 X。X 仅在无 active ref 且本地缓存预算需要回收时删除；检索只返回当前发布投影，不被旧缓存干扰。

## 锁序审查

| 子系统 | 统一锁序或避免等待规则 | 分布式结论 |
|---|---|---|
| turn 入队/取消/完成 | `conversation → turn/approval → admission trigger → director owner → director conversation → global usage` | MySQL 仍是权威；导演反向发现候选时对 conversation 使用 `SKIP LOCKED`，不会持 scheduler 锁等待 API。 |
| media 入队/领取/完成 | `conversation（需要事件时）→ media_job → media owner → media_job_queue → category usage → resource usage` | 超时领取已改为拿不到 conversation 就不改；租约、任务 ID、投影计数仍在同事务提交。 |
| sandbox | `conversation（需要事件时）→ media_job → sandbox_agent_job → allocation attempt` | execution/revision/capability fence 不变；旧 Worker 仍不能提交新 execution 或越过当前 job lease。 |
| provider | `media_job → provider admission mutex → provider_attempt`；迟到 acceptance 只锁原 attempt | task_id/幂等 key/账单回执语义不变；迟到回执不需要旧 Worker 重新取得 job lease，但不能推进业务终态。 |
| material refs | `reference row（稳定主键序）→ material_version_usage（item/version 排序）` | 精确版本、active/retained 计数和 X/Y 语义不变；清理仍以 refs 为审计真相。 |
| material publish/index | `material_release_state → item/version/search projection`；indexer 只持 SQL leader lease，不跨远端 Milvus RPC 持事务 | 两个相同配置 indexer 的 leader/standby 协议不变；旧 collection 和旧 task ref 不被覆盖。 |
| SSE | 先独立确保单个 quota key，再 `所有 shard（排序）→ owner（排序）→ conversation（排序）→ reservation` | 额度仍是集群/账号/对话三级 SQL 权威；Redis 不参与；没有实例 ID，也没有死锁重试。 |
| conversation deletion | child ref→usage；删除任务到 `finalizing` 后释放 job 锁，再更新 conversation | 新状态是内部可恢复协议；对外仍为软删除，conversation 在 API 提交删除事务后立即不可见。 |
| offline migration | 维护屏障和迁移命名锁排除所有写者；权威表摘要与可重建投影校验分离 | 重复迁移允许投影 mtime/派生行重建，但任何业务权威原列或行变化仍立即失败并保留快照。 |

数据库触发器也纳入审查：`queue_admission_usage` 始终按 category、空 owner（全局）、具体 owner 的稳定顺序更新；`conversation_activity_state` 只锁当前 conversation 的单行投影。queued→running 的 admission 活动数净变化为 0，不会在 scheduler 已持锁后反向获取 admission 计数行。

## 分布式协议影响

| 改动 | 对现有跨服务字段/身份的影响 | 重启、迟到与恢复 |
|---|---|---|
| SSE shard 选择 | `token`、namespace、owner、conversation、expires_at 均不变；`quota_shard` 仍为内部整数且从不返回客户端 | 旧 reservation 按已存 shard 正常释放/回收；新连接可选择其他未满固定 shard；所有 API 配置相同。 |
| 媒体超时锁序 | 不改变 job status、phase、lease、deadline 或错误结构 | conversation 忙时不产生半终态，下轮任一 Worker 按同一 deadline 重试；取消结果优先提交。 |
| 沙箱准备锁序 | 不改变 allocation token、execution id、revision、capability 或 retry count | 旧/迟到 Worker 仍受 media lease 和 execution revision 拒绝；恢复事件仍写同一 job。 |
| 删除 finalizing | 只新增已有 VARCHAR state 的内部取值，不改表、不改 API payload | job 进入 finalizing 后任一 leader 可重复完成；conversation update 成功而 job update 失败时，下轮幂等收口。 |
| 素材引用排序 | 不改变 ref 唯一键、active/released_at、usage 数值或对象存储引用 | 正在运行的精确版本仍不能删除；不同 Worker 以相同 item/version 顺序提交，不需要实例身份。 |

因此，本轮没有修改浏览器、SSE event、DSH tool、媒体任务、沙箱 receipt、provider receipt 或素材包的外部 JSON 协议；没有新增实例专属配置，也不依赖同机共享文件。

## 验证矩阵

| 范围 | 验证 |
|---|---|
| API/turn/approval/media 回排 | `check_task_contract.py`、`check_turn_handoff.py`、`check_workflow_timing.py` |
| 导演/媒体两级调度 | `run_mysql_queue_checks.py`、`check_media_claim.py`、`check_media_expiry.py` |
| provider 迟到/冲突/失租约 | `check_distributed_handoffs.py` |
| 沙箱分配、恢复、事件、receipt | `test_sandbox_recovery.py`、`test_sandbox_security.py`、`check_task_contract.py` |
| 素材版本、跨 Worker 路径、Milvus | `test_material_path_portability.py`、`check_material_v2_architecture.py`、`test_material_indexer_housekeeping.py` |
| Redis/SSE 跨实例恢复 | `check_sse_ingress.py`、`check_sse_limit.py`、历史/唤醒 SQL 回归 |
| 真实阶段交接 | V3 stage matrix：脚本输入解析、远端脚本、产物回收、视频验收等 10/10 |

最终执行结果：159 个单元测试、28 个导演/媒体/准入并发 SQL case、5 个迟到回执与跨 Worker case、7 个最终 schema/可恢复维护 case、58 个扩展真实依赖/并发 case全部通过；724 条 SQL/DDL 清单全部绑定当前源码及周边逻辑，待审为 0。媒体超时与取消、素材 ref 与 usage、SSE close 与 reap 均包含并发交错用例。

本报告证明的是当前列出的协议和故障注入边界，不声称能替代外部供应商自身 SLA 或任意规模的网络分区压测。线上容量仍以配置上限和逐级压测为准。

SSE 结构修复额外执行 30 轮、共 960 次并发建连尝试：每轮集群额度 8/8 精确使用，MySQL 冲突为 0；释放后连接投影为 0。该压力回归未启用死锁或锁等待重试。
