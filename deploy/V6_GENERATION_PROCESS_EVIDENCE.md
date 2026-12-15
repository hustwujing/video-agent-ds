# V6 生成与检索模型原身份过程验收

本次只补既有四个 Case 的过程证据，不改变生产 SQL、账本、队列、错误协议、容量或供应商调用。使用独占随机 MySQL 测试库、真实事务、真实文件锁与有界线程池，生成供应商是原测试内受控回执；检索模型只执行原持久账本接口，不发送模型请求。不能据此宣称云端可用、真实生成成功或十万到达验收通过。

## 四项范围与恢复断言

| Case | 实际路径与原身份断言 | 预先声明的故障观测 |
| --- | --- | --- |
| RM-GENERATION-BATCH-003 | 七个已完成原供应商 task，单线程与双线程各一轮，每轮每个原 task 查询一次，合计十四次；没有 generate。每轮更换原 job 的 lease 后，旧 lease 调用抛错且查询计数不增。原 request key、task、conversation、completed 账本及零新增费用保持。 | 两个批次返回 `COLLECTION_FAILED/collection`，每条 result_count=7；两次 `lease_lost/ownership`，每条 result_count=0。 |
| RM-PROVIDER-UNKNOWN-001 | 同一视频执行两次，实际受控供应商提交仅一次；即便输入 adapter policy 允许 fallback，仍只有 primary。真实提交命令的 idempotency key 与原 job/item/tier 派生键相同，SQL 仅一个 unknown 原记录；受控 receipt 敏感字段继续被过滤。 | 一条原 `provider.submit.end` 的 `UPSTREAM_ERROR/submission`，result_count=0；两条实际工具返回 `SUBMISSION_UNKNOWN/reconciliation`，每条 result_count=1。 |
| RM-V4-DISCOVERY-MODEL-002 | reserve 原请求、持久取消、禁止再次 reserve、按原任务 finish cancelled、接纳原 request key 的迟到 receipt。只有一个 completed 模型账本；父 job 的 status/result 与原 turns 集合不变，未决占位结束。 | 一次 `cancelled/cancellation`，result_count=0。 |
| RM-V4-DISCOVERY-MODEL-006 | 原 job.started_at 在自有库设为十分钟前；reserve 被总期限阻断，零模型账本，原 lease/status/started_at 不变。无发送、无新任务、无重新起算。 | 一次 `discovery_timeout/reference_research`，result_count=0。 |

故障规则位于 `tests/v6_generation_process_evidence.py::EXPECTED_ERRORS`，按准确 selector、注入点、code/phase、最小和最大次数及有界实际数据匹配。原 provider 事件缺阶段字段时，测试只在真实提交边界绑定 submission；不改生产事件、不抹去原错误码或原因。其他错误继续导致失败，缺失预期事件或来源继续待核查。公共 manifest 由集成人统一登记，本次未直接修改。

## 采集与边界

使用原 `DirectToolEvidence` 包装真正执行的接口。三个必需审查均执行实际断言后才输出数值，包含原 SQL 行与受控调用计数；没有按最终成功补造生命周期。发现取消、失租等异常时记录原失败调用并重新抛出，由原测试明确断言。未知提交和回收失败的实际返回也作为错误观测保留。

原未知提交测试的 `assertLogs` 会替换日志 handler，现改为并行观察真实 LogRecord，保留公共 telemetry 输出与独立 collector；最多 512 条。每个 case 最多五次显式工具调用，生产批次内部原日志仍完整进入外层采集。原模型 request key 由 reserve 实际返回及 receipt 实际返回的 fixture 事件绑定，未记录模型输入/输出正文。未创建 Agent，工具模式明确为 direct_tools。

外层 `run_unit` 对准确四 selector 分别运行：每项 180 秒、1 MiB 采集界限、套件并发一。保存原 raw、SHA、独立 collection、claim 和逐 selector 业务结果。测试库仅 127.0.0.1:13307、随机 `xiaobai_claim_check_*` 名；原 fixture 最终删除自己的库，临时目录自动退出清理。未访问生产业务、未调用付费模型/供应商、未变更全局服务。

新增读取仅在测试库：provider 按原 job_id、LIMIT 2 或 8；discovery_model_attempts 按原 job_id、LIMIT 1 或 2；media_jobs 按唯一 id；turns 沿既有 conversation_id/sequence_id LIMIT 3。无 JOIN、无逐镜新 SQL、无在线查询放大。生产 SQL 清单与 source-bound review 不变。六种测试读取已在自有单行夹具实际 EXPLAIN：provider 为 uk_provider_request/ref，media 为 uk_media_id/const，discovery 为 uk_discovery_call/ref，turns 为 uk_turn_dedupe/ref；均估算一行。计划保存在 sql-plans.json，这仅证明这些精确测试查询的实际访问路径，不是历史规模或容量证明。

## 实际验证

私有证据目录为 `.data/source-migration/v6-generation-process/`：`manifest.json` 是准确四项私有 manifest；`final-*-process.json` 与对应 `.raw.log` 是最新外层采集；`final-summary.json` 保留逐项业务/过程结论。

四项最新业务均 true、过程均 passed，实际错误观测分别为 4、3、1、1 条，全部属于上述原故障契约。首次期限 Case 因新增测试把空 tuple 与空 list 比较而失败，已按零行断言修正，`first-*` 原失败和 `empty-result-fixed-*` 精确修复回归均保留；没有修改历史报告或产品实现。两个完整套件共 26 项在 29.001 秒业务回归通过。独立重新读取四份原 raw，全文 SHA 与报告一致，重新采集后四项仍 passed；另外每项追加一条同身份未声明错误的纯内存负向控制，四项均被判 failed，证明精确策略没有宽泛放行。原始字节复核见 independent-raw-review.json。普通其他 selector 没有因此新增过程通过声明。
