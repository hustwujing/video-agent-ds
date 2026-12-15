# V3 导演夹具的 seed 移交与清理

范围仅 `tests/run_real_v3_director_extensions.py` 的三个既有 selector：`director_extract_qc_continuation`、`exact_reference_video_audit`、`director_agent_custom_work_continuation`。不修改 `run_real_material_shoot.begin_cleanup`、产品删除接口、公共清理 helper、manifest 或业务任务。

## 原故障与行为

这三个用例完成素材 seed 后主动释放人工 director lease，再让真实 DSH 执行。原 finally 却调用要求人工 lease 仍有效的素材拍摄清理器，因此业务完成后清理会被 `director_lease_changed` 拒绝。不能恢复旧 lease，也不能放宽其他仍持人工 lease 的用例。

调用者现在先取得准确 `uid/cid/tid/lease/username`，再执行本地证据持久化和方案准备。每次创建独占 `DATA/real-machine-results/v3-director-handoff-*` 目录（0700），记录（0600）使用 `O_EXCL/O_NOFOLLOW`，单文件最多 4096 bytes，文件及父目录 fsync。五种固定记录名称分别用于身份、移交意图、移交完成、删除意图和删除回执；不覆盖旧记录。原 lease 只存在私有身份记录，输出不打印它。

`handoff-intent` 落盘完成后才进入 seed 事务。先按原 cid、owner、lease、有效期及 director_turn_id CAS 清除父租约，再按原 tid/cid/owner/running CAS 完成 seed 并释放其素材引用；同事务回滚保持原状态。提交后才保存完成记录。重复移交因原意图文件已存在拒绝，不重写身份，不重新创建 seed。提交或完成记录不确定时，随后只能核对原行，不能恢复原 lease。

磁盘或 fsync 失败发生在 seed 释放前时不执行移交 SQL。调用者仍持原 case，finally 明确报告 `seed_journal_unavailable`、准确 owner/cid/seed turn 及 `cleanup_complete=false`，保留原异常；不会因为 case 丢失而报告 `cleanup(None)=true`。原 SQL `create_case` 自身的提交回执不确定仍属于原入口的独立缺口，本修复不增加该调用的自动重试或声称覆盖其提交前身份持久化。

## 结束、拒绝和恢复

未开始移交的夹具继续使用原人工租约清理器。已开始移交的夹具先核对私有原身份与原 seed completed：

- owner/seed 身份不匹配、父租约或导演轮次仍存在，保留原夹具。
- discovery 模型 started/unknown、媒体 queued/running/cleanup、原 job 的 active/retiring 沙箱、started/unknown 网关请求，以及 started/unknown 导演模型请求均拒绝清理。历史软删行也参与未决检查；数量超界不当作安全。
- 满足条件后调用既有 `api.studio.delete_conversation(cid, uid)`。这是测试侧直接调用既有 owner 删除协议；不冒充一次 HTTP 登录，也不创建 session。删除接口在父锁内重新检查 owner、活动 turn/media 和 provider 未决状态，处理检查后出现新任务的竞态。
- 然后调用 `owned_case_cleanup.finish(session_revoked=True)`；该账号由 `create_case` 创建，未建立 HTTP session。只等待该 cid 的后台删除 job，最长 300 秒／151 次检查；只在其真正 done、父 deleted、无租约且账号唯一属于该会话时归档。不会调用全局删除 worker，不取消真实导演、媒体或外部任务。
- 删除意图先 fsync，然后只调用一次删除。HTTP 拒绝、超时或回执保存失败均保留原记录，不自动重发；再次调用若原 cid 已在删除中，只观察原删除和账户归档，若仍未删除则 `original_delete_unconfirmed`。明确拒绝后的再次操作也需要单独处理，不在本入口自动重试。

三项原业务断言和返回值保留，成功 `emit` 移至 finally 清理成功之后。清理拒绝或不确定不先打印 passed。已有业务异常仍优先抛出，清理只追加有界原因、原身份和异常类型，不输出异常正文、模型输出或凭据。

## SQL 与资源审查边界

新增/修改 SQL 仅位于测试入口；没有新增运行期产品查询、配置、索引、队列或外部任务。最终准确 SQL 清单在本轮私有 `v6-director-fixture-handoff/queries-bounded-four.json`（初轮 `queries.json` 保留），含所在函数和 query/function SHA。

| 函数 | 查询／写入 | 既有索引与边界 |
| --- | --- | --- |
| `finish_seed` | 父 lease CAS、seed status CAS | 更新目标各至多 1 行；实际 EXPLAIN 父为 `uk_conversation_id` range／估 1，turn 为 `uk_turn_dedupe` 的 conversation_id 前缀 range／估 1（不是实测固定使用 `uk_turn_id`）；父→turn→原素材引用锁序，同事务，文件 I/O 全在事务外 |
| `handoff_cleanup_state` | 原父、原 seed | `uk_conversation_id`、`uk_turn_id`，各 LIMIT 1 |
| 同上 | 原 cid 媒体身份与状态 | `ix_media_conversation`，按其余索引列排序，LIMIT 5；4 项加一哨兵 |
| 同上 | 原 jobs 沙箱／网关未决 | 最多 4 个准确 job ID；`uk_allocation_attempt`／`ix_gateway_job_state`，各 LIMIT 1；不按用户扫描，不逐 job 查询 |
| 同上 | 原 cid 导演模型状态 | `ix_director_model_delete`，按 is_deleted/id 顺序，LIMIT 65；64 项加一哨兵 |
| 既有调用 | discovery 未决 | 复用原 `idx_discovery_conversation` 两状态端点，不写模型账本 |
| 既有调用 | API 删除及 owned 等待/归档 | 复用原 owner、活动/未决、唯一会话及准确删除 job 门禁；不绕过、不新增全局轮询 |

每次清理的新增守卫最多 6 条直接 SELECT，加原 discovery helper 1 次；没有循环查库/N+1。这里只说明静态索引和返回边界，`IN` 对应历史尝试的实际扫描计划仍需独立 SQL 复核，不能用 LIMIT 1 宣称扫描一行。本次验证时 r8 尚未启动；为避免干扰后续隔离库快照，本子任务未建删库、执行 DML 或云调用。主线程独立执行只含 EXPLAIN 的计划核验。该测试维护不代表新容量认证，不改变十万到达目标或生产并发限额。

原 10 个计划保存在私有 `actual-explain.json`：原 gateway 查询在 IN 64 时选择覆盖索引全扫描（`type=index`／估 113），不视为通过；追加原 job min/max 的候选仍为 index，证据独立保存在 `gateway-range-candidate.json`，没有据此改源码。修正只收紧这三个夹具的原媒体任务清理预算：最多 4 项，读第 5 项即 `fixture_job_bound` 保留，不再执行 allocation/gateway 查询。extract_qc 与 agent_custom 原断言各只允许一种且一个 job；exact_reference_video_audit 显式提交一个 video_read 并等待导演回执，但原代码没有总 job 数为 1 的断言。三个新建专用 cid 都没有需要 64 项媒体任务的用例设计；超预算仅拒绝清理，不删除未核对任务。`gateway-batch-plans.json` 实测原 IN 2/4 为 range（估 36/72），8/16/32/64 为 index（估 113），因此采用最多 4 项准确原 ID 的一次查询，保持原 IN 集合、状态及 LIMIT 1，无分批往返或新索引。这个计划不证明每个 job 历史请求扫描恒定，也不构成规模容量认证。第一次在 READ ONLY 事务执行 EXPLAIN UPDATE 被 MySQL 1792 拒绝，随后仅在普通事务执行 EXPLAIN 并 rollback，没有执行实际 UPDATE。估算行数不冒充实际扫描或容量验证。

最终 `final-bounded-four-explain.json` 绑定当前入口源码 SHA，包含原 cid 的 media 查询、原 job 和 4 个乱序稀疏 ID（包含原 job）的 allocation/gateway 共 5 个实际 EXPLAIN。media 使用 `ix_media_conversation` ref／估 2，无 filesort，LIMIT 5；allocation 使用 `uk_allocation_attempt`，单项 ref／估 1、四项 range／估 4；gateway 使用 `ix_gateway_job_state(job_id,state)` range，单项估 18、四项估 72。五个计划均无 ALL/index 扫描。media 只读取原会话索引前缀的至多 5 行；allocation/gateway 只定位至多 4 个原 job 的对应索引区间，返回至多 1 行。历史请求数仍影响区间扫描量，估 72 不是硬扫描上限，也不是十万用户容量证明；这里没有通过提高 SQL 次数解决计划问题。主线程仅执行 EXPLAIN SELECT，未实际执行业务 DML。

## 离线验证

`PYTHONPATH=.:tests:dsh-worker .venv/bin/python -m unittest tests/test_v3_director_cleanup_handoff.py -v`

14 项普通组件测试通过。默认禁止 socket 建连与真实 `db.tx`；特定分支使用受控组件桩，不能列为无 Mock 真机通过。覆盖原身份和私有权限、fsync 失败不释放、准确 CAS、失租、提交回执不确定、active/unknown/外 owner/历史哨兵拒绝、删除竞态/丢回执不重发、准确原删除重入、原异常优先、未移交保持旧 helper，以及三用例清理失败没有成功 receipt、清理成功后才 emit。

初轮 11 项及加入评审修正后的 13 项原日志均保留；补充边界后的完整 14 项日志另存；0/1/4 个原任务、4 个乱序稀疏 ID 参数和第 5 项哨兵拒绝均覆盖，超界时没有后续 allocation/gateway 查询。原三个业务函数中的 8 条 raise/assert AST 完全保留。没有重新执行这三个真实导演用例，也没有把缺少的过程 claim 补造为通过。它们仍需按独立执行计划、费用门禁和真实过程证据验收。

发布仅同步已提交测试与文档，不需要产品重启、迁移或前端发布。原保留夹具不得通过新建任务“恢复”；须按私有准确原身份核对，未知情况继续保留。
