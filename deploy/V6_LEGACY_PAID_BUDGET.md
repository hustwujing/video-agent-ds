# 旧生成验收入口的累计预算与原身份

本次仅修改测试入口及离线验证，不改生产生成协议、配置、DDL、素材清理器或现有原任务。没有运行 SQL、供应商请求或服务重启。普通组件验证不能替代真实供应商、部署后业务和统一过程验收，也不构成十万用户容量认证。

直连验收的能力预检、控制用例固定规格、预算、原单取消和流水断言见[直连执行与能力边界](V6_LEGACY_PAID_ENTRY_BOUNDS.md)。本页历史组件结果及 EXPLAIN 只覆盖当时版本。

## 入口范围

| 入口 | 保留的公开 Case | 范围 |
| --- | --- | --- |
| `run_real_paid_matrix.py` | RM-PAID-SINGLE/BATCH/SEQUENTIAL/DEDUPE/CANCEL/RESTART/CHANGE-001 | 原 7 个生成 selector；顺序三镜、改主意两夹具共享整次预算 |
| 同上 | RM-PAID-EDIT-RESTART/EDIT-CHANGE-001 | 原 2 个沙箱 selector；不伪造生成报价 |
| `run_real_v3_template_shoots.py` | RM-V3-GESTURE-001、RM-V3-SEAWATER-001 | 原两种模板业务断言，整次调用共享预算 |
| `run_real_upload_reshoot.py` | RM-UPLOAD-RESHOOT-001 | 原上传视频／角色图绑定及产物断言 |
| `run_real_material_shoot.py` | 原独立入口 | 原素材包、镜头及产物验证 |

[生成域入口](V6_GENERATION_DOMAIN_BUDGET.md)、[导演 seed 移交](V6_DIRECTOR_FIXTURE_HANDOFF.md)、V3 stage matrix 均未改。公共 `create_case` 默认调用签名行为不变；新可选 `original_identity` 只让本次入口先持久原 uid/cid/turn/lease，复用原事务。`submit_when_admitted`、`begin_cleanup`、`cleanup` 的实现不变。`submit` 的所有实际调用者已接入必填 budget，不存在缺预算静默提交。

## 预算、身份与恢复

四入口都要求 `--max-credits` 为 1–100000 的十进制整数；`--timeout` 为 1–2400 秒，缺项／非法值在创建夹具前拒绝。仍须既有付费运行授权开关。预算是本次直连报价的 credits 合计，不是美元上限或供应商最终账单；不得预设常数替代报价。实际 `Tools.approval` 返回 pending 原确认、quote.domain/phase、items 的准确 ID/credits 和 estimated_credits，校验目标集合与合计后才批准。

整次调用仅一个 `PaidInvocation`。先独占创建私有日志，再记录预分配 uid/cid/seed turn/lease；创建未知也保留原身份。编译后先记录 run、manifest 摘要、原目标，再取得真实报价；原 approval、完整参数、准确 media dedupe key 和累计预留落盘成功后才能批准及提交。media job ID 由原提交事务生成，返回后立即持久；若提交回执丢失，只能用已保存 cid/turn/kind/run/参数及 dedupe 对账原任务，不能声称提交前已有 job ID，也不能再调用脚本新建任务。

重复确认测试第二次使用完全相同 approval/参数，仍断言同 job，并只预留一次费用。任何取消、失败、未知、写盘失败都不自动退还预留。真实供应商历史按原 job/cid 查询，包括归档行；最多 64 行、第 65 行拒绝。通过须有每个原目标对应的唯一 completed、原 task ID、工作区交付与核销证明。unknown/expired_unknown/closed_unknown/缺目标均保留 blocked。只有原 Case 自己的业务断言已通过，资源对账也通过，才能允许下一阶段；失败终态本身不是业务成功。

沙箱提交前持久准确原 cid/turn/lease（fixture）、空 run、spec 与参数摘要，返回后持久原 job/sandbox；追加修改持久原 follow turn 与更新意图，重启前持久原 job 和与部署数一致的完整 Media Worker 清单。`--max-credits` 不报价沙箱模型费用；日志另记录实际 `SANDBOX_REQUEST_BUDGET`、`SANDBOX_TOKEN_BUDGET`、`SANDBOX_TASK_SECONDS`、`SANDBOX_PREPARATION_SECONDS`、`SANDBOX_PROVIDER_REQUEST_TIMEOUT_SECONDS`、`SANDBOX_CAPACITY`。这些是既有运行限制快照，不是美元总价或新的服务配置。结束保留原 revision/执行 revision/分配次数断言，另确认原 job 无未退役 allocation 和 started/unknown gateway 请求。

重启验收新增 `media_restart_proof.py`。按 `MEDIA_WORKER_COUNT` 核对活动单元和
`MainPID`、`InvocationID`、`NRestarts`。只在独占窗口使用，脚本对活动任务再做两次
有界抽查。抽查不构成停写锁，仍须按部署清单隔离其他用户的工作。原视频任务必须仍为
`await_provider`、已释放租约、原单唯一且处于 `accepted`。已完成的任务不能证明接管。
落盘重启意图后只调用一次服务管理器。逐实例确认 MainPID 和 InvocationID 均已替换。
显式重启可以将历史自动重启计数清零。前值必须有效，重启后 NRestarts 必须为 0，
前后相等但非零也拒绝。运行 test_media_restart_proof 和 test_legacy_shoot_capture，
发布或回退仅同步测试与文档，无需变更服务、配置或数据库。新激活身份生效后须观察到原受理回执，再按同一
request_key 和 task_id 核对完成记录与可播放原件。未观察到中间状态时保持未证实，
不重复重启或付费。沙箱场景核对原 sandbox_id，保留原分配与回收检查。

两个 restart Case 必须显式 `--allow-service-restart`，且只能在根代理已安排的独占窗口运行。默认集合仍含全部 9 个 selector；没有独占窗口时明确拒绝默认运行，不悄悄漏掉两个 Case。选不重启的 selector 不要求此参数。恢复原受理／未知请求不属于重新运行入口，禁止换输出目录重复付费。

## 日志与清理

默认输出为 DATA 下新的 `real-machine-results/legacy-paid-*/report.json`，也可指定 DATA 下未存在的私有输出。目录 0700、文件 0600；禁止覆盖已有报告或 symlink。每次变更先临时文件 fsync、原子替换、父目录 fsync。单报告最大 256 KiB、最多 32 个夹具／提交／结果，超过边界失败并保留原现场。日志含原 lease，只能留私有目录，不提交或输出其内容。

未知创建／报价／提交／回执／日志写入均停止后续工作，不自动重试外部副作用。唯一既有准入重试仍仅处理 `Overloaded` 明确事务回滚，同原参数最多 300 秒，不能用于未知提交。清理仍走既有 owner/租约/未决请求协议；任何未知、清理失败或业务失败先保留原身份，原异常优先。成功 receipt 只在清理成功后发出。不能以新日志替换旧失败，不能把这些业务日志等同于统一 collector 的完整工具证据。

## 直连迁移前的 SQL 与资源边界

新增或改变查询仅在测试进程：

- 原审批 ID 唯一索引 `uk_approval_id` 读 pending scope（LIMIT 1 FOR UPDATE），同原 cid/run/phase；一次原 parent 租约／owner／director turn／取消检查，加准确原 turn 的 running/cancel 校验并锁定后，按原 generation scope 当前版本校验，再 pending CAS。查询往返增加，但无事务内文件／网络操作；报价与日志 fsync 都在 SQL 事务外。
- 原 provider job 的 `uk_provider_request(job_id,request_key)` 强制索引、按 request_key 顺序 LIMIT 65；原 cid 同时核对。受理轮询沿既有 180 秒／1 秒间隔，结束一次对账；不做跨 job 列表或 N+1。
- 原 sandbox job 的 `uk_allocation_attempt(job_id,attempt_no)` 与 `ix_gateway_job_state(job_id,state,id)` 各 LIMIT 1，遇未决立即保留，最多两个读取往返。
- 生成和沙箱 seed 完成改为公共测试 helper：同事务按父锁→原 turn 的 id/cid/owner/running/cancel_requested IS NULL CAS（必须 rowcount=1）→素材 release。提交后发生取消／失租／原 turn 已终结时拒绝迟到完成，不覆盖 cancelled，不释放原引用。批准处去掉重复父查询；批准事务为 5 条有界 SQL（含原 generation projection），完成事务两条权限／CAS SQL 后复用原素材释放。
- `create_case` 三个 INSERT、沙箱 follow turn/update/revision/count 查询仍列入改动函数审查，原 SQL/参数不变。原 allocation COUNT 是单 job 既有观测，本次没有把它宣称为新全历史容量证明。

精确 SQL、所在函数／参数表达式／SHA 及原语句保留对比生成在私有 `.data/source-migration/v6-legacy-paid-budget/queries-v3.json`。这里只声明源码索引依据，实际 MySQL EXPLAIN 待根代理只读审查；本轮未连接 MySQL；新增离线 SQLite 内存 SQL 验证 NULL 谓词，不证明 MySQL 计划或锁行为，不伪造执行计划。无生产 SQL、schema、阈值、队列、Redis 或同类型实例配置改变。

## 直连迁移前的验证记录

`tests/test_legacy_paid_budget.py` 28 项普通离线验证通过：缺预算、准确身份先持久、创建／提交未知、累计跨夹具、重复只预留一次、超预算、畸形报价、fsync 故障、原回执与目标集合、取消不退费、原异常／清理、原两沙箱及全部九 selector 和独占重启前置检查；生成与沙箱实际入口提交后注入取消／失租／owner变更／原turn终结，验证无素材释放和后续执行。包含实际本地 Tools.quote→CLI compiler dry-run→真实本地对象文件，SQL approval 边界仍是受控替身，不能冒充数据库／付费真机。

相邻生成预算 13 项、导演 handoff 14 项普通回归一同通过，共 55 项；6 个 Python 文件语法、规范链接和 git diff 空白门禁通过。原业务拒绝条件 AST 对比保留 36 项（仅归一新增 budget 调用参数）。结果记录在私有最终报告。根代理复核 SQL 后统一提交；后续实际运行必须传授权累计预算，保留原 manifest Case、所有业务阶段、原服务日志和独立过程判定。本次没有新增公开 Case、没有改 manifest，现有 45 秒及其他已受理任务不受影响且不得重提。

### v3 审查纠错

根代理实际 EXPLAIN 发现 v2 把真实 nullable `DATETIME(6)` 的 `turns.cancel_requested` 错写为 `=0`，正常 NULL 行不会匹配。两条准确原 turn 查询现使用 `IS NULL` 和 `FORCE INDEX (uk_turn_id)`；不变更 schema。离线测试直接读取真实 DDL 并执行源码中的两个谓词（仅移除 MySQL 索引／锁语法），覆盖 NULL 正常、取消时间戳、终态、删除及错 owner/cid/turn，同时证明旧 `=0` 拒绝正常 NULL。原 v2 日志和 `actual-explain-v2.json` 保留，原 mock 通过不代表数据库行为通过。v3 实际 MySQL EXPLAIN 仍待根代理，不宣称 SQLite 证明 MySQL 并发或索引。

根代理 v3 实际只读 EXPLAIN 已保存 `actual-explain-v3.json`：7 条均无 ALL/index/index_merge。provider 为 uk_provider_request ref 估 1 行；allocation 为 uk_allocation_attempt ref 估 1 行；gateway 为 ix_gateway_job_state range 估 16 行；complete_seed 为 uk_turn_id range 估 1 行；approval UPDATE 为 uk_approval_id range 估 1 行。两个 SELECT 因原记录当前不是 running/pending 而为 no matching const；这不证明实际待处理行的行为或竞争结果。未执行 DML，原 v2 计划仍保留。
