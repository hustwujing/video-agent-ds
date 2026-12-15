# V3 导演 seed 真机入口保护

本次只改测试入口，不改产品、共享 `begin_cleanup`、schema、服务预算或供应商协议。三个原 selector 保留：`director_extract_qc_continuation`、`exact_reference_video_audit`、`director_agent_custom_work_continuation`。原本地蓝图、原镜头、QC、参考图审片、沙箱委派、原回调／checkpoint／附件／阶段不重复断言均保留；没有启动任何云任务或写生产业务数据。

## 原身份与未知提交

`tests/director_seed_journal.py` 在 SQL 创建账号／会话／seed turn 前预分配准确 uid/cid/tid/lease/username，私有目录 0700、日志 0600，文件和父目录 fsync。原 `create_case(original_identity=...)` 使用这些身份，不重建账号或租约。最初身份日志失败时尚未调用 SQL 创建；创建提交回执或随后日志失败时，调用者仍持有原 case，报告未清理并保留身份。

日志分别保存创建、准备工作区、原 seed 交接、用户消息入队、直接 video_read 提交的意图。入队前保留准确 dedupe_key/source/payload；video_read 前保留原 cid/turn/lease/run/args 及产品实际指纹算法产生的 dedupe_key。只有原返回的有效 turn_id/job_id 等回执落盘后才解除阻断。日志不是恢复提交器，不能用它重发未知操作，也不通过重新创建夹具“恢复”成功。

所有操作单在途且同类操作不可再次提交；单操作参数最多 32 KiB、日志最多 128 KiB、最多 6 条操作。unknown、缺身份回执、提交后落盘失败、取消／失租均阻断后续 handoff、enqueue、submit 和清理。取消不自动重试或恢复旧 lease。原异常优先于清理异常，成功 receipt 仍在原业务断言和清理完成之后。

这三个 Case 不批准生图或生视频；导演、审片和沙箱可能收费，沿用服务已有请求数、总期限、槽位预算。日志保存验收进程的相关实际配置快照，但不把它当成服务配置一致性证明或美元上限。

## 期限与资源

CLI 四个 selector 均受 1800 秒整次主线程总墙钟，三个 seed 的准备、等待和清理都包含在内；已有 native selector 的总期限不变。每个 seed 日志还维护原剩余期限，媒体等待受原 TIMEOUT 和剩余期限双重限制，清理最多 300 秒且不得延长整次期限。原请求超时不代表远端取消。

`wait_conversation` 每轮仅 2 条原 cid 查询，媒体最多 4 行加 1 哨兵、turn 最多 64 行加 1 哨兵。媒体按已有索引顺序读取后仅对有界结果按原 pk_id 排序，保持原行为。每秒最多一轮，1800 秒外层硬期限；超过数量即失败，不截断后声称完整。直接 video_read 每轮按原唯一 job 查询 1 行，并核对原 cid/seed turn/kind；结果投影最多 256 KiB。

QC／剪辑回执先使用已观测的准确原 job.id 和提交 turn，再按 `uk_turn_dedupe(conversation_id,'media:'+job_id)` 定位唯一 callback turn；复核 owner/source/status/origin_turn_id/payload.job_id。原 job.completed 按 `ix_event_ref` 读取至多 2 行，重复或缺失拒绝；原 callback 的 assistant.message 按 `ix_event_turn_kind` 与完成事件之后的 seq 查询。checkpoint 最多 256 KiB；QC 附件按 `ix_asset_conversation_id` 读取最多 64 行加哨兵，保留原 image 数量断言。没有 JOIN、子查询、COUNT 或逐 job 查库。

审片阶段只读取原 job 的 stage 投影，最多 128 行加哨兵，每条最多 128 字节；超过边界拒绝，不丢掉阶段后执行“不重复”断言。阶段值由 SQL 有界投影，原供应商正文不输出。审片 engine／engine_errors 也保留明确字数／数量边界。

## 事务与取消

准备工作区的远程快照仍在事务外；写入时先原 `db.fence` 锁父，核对 owner/director turn/取消，再锁准确原 seed turn，要求 running 且 cancel_requested 为 NULL，最后父 CAS 和原 workspace projection 在同事务完成。两个取消字段均为真实 nullable DATETIME；父 CAS 使用 `director_cancel_requested IS NULL`，不能用 `=0`。原 handoff 的父→turn→素材引用释放 NULL CAS 没有放宽。

交接后继续走已批准的自有 cid 删除、原资源终态检查和 owned 等待／归档协议，不复活 seed lease。原创建、提交或日志结果未知时不进入删除。原共享清理函数及其其他调用者未变。

## 验证范围

普通离线组合 50/50 通过：17 个新 seed 合同、14 个原 handoff 合同、19 个共同 Client 合同。包含真实私有文件与 fsync 失败注入、准确意图在调用前存在、提交 commit 丢回执、缺／外身份、unknown 禁止后续操作、列表／字节哨兵、准确回调身份、迟到取消及真实进程 alarm 覆盖。组件使用受控返回，不冒充实际模型、MySQL 并发或云可用性。

私有证据目录：`.data/source-migration/v6-director-seed-safety/`。`queries-v1.json` 记录本次 11 条新增／改写 SQL、参数、函数与源文件 SHA；`actual-explain-v1.json` 保留全部实际生产 EXPLAIN，仅使用已完成的历史自有 Codex 身份，普通事务最后 rollback，无 DML/DDL，没有触及本轮在途 video 或隔离测试库。

实际 7 条有表路径均为 ref/range：parent UPDATE 使用 `uk_conversation_id` 估 1；media 列表 `ix_media_conversation` 估 1；turn 列表 `ix_turn_conversation` 估 3；原完成／进度 `ix_event_ref` 估 10；回调摘要 `ix_event_turn_kind` 估 1；附件 `ix_asset_conversation_id` 估 8。没有 ALL、index 全扫或 index_merge。其余 4 条唯一定位因原记录已归档为 no matching const，不能当成真实 active 行行为证明。

UPDATE 的 SET 参数为明确不执行的计划常量，WHERE 使用原身份且原 lease 实际为 NULL；摘要计划使用原已知 turn 和 seq=0 测访问路径，不宣称该 turn 是真实 callback。原资料及查询 SHA 一并保留。这些 EXPLAIN 和低并发普通用例都不是十万用户容量认证；实际三条真机与统一过程验收尚未执行，不能升级历史结果。
