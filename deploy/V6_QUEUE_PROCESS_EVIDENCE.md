# V6 队列 SQL 28 项过程证据

全量 r3 的 `queue_sql_models-01/unit-001` 原 28 项业务通过，但没有逐 selector 过程 claim，因此原结果保持 28 needs_review。本改动为同一 28 项增加测试侧证据，不修改产品 SQL、队列、租约、准入、重试或外部执行路径，不改 Case ID。新的独立执行结果另存，不回填原报告。

## 执行与采集边界

`tests/run_mysql_queue_checks.py` 仍先创建随机 `xiaobai_claim_check_queues_*` 数据库，加载最终 schema，并在 finally 删除准确自有数据库。现在还使用已有 `owned_redis()` 创建自有 loopback Redis（核对真实 PID、独占随机 prefix、64 MiB、有限启动及退出期限），覆盖真实 SQL 提交后的缓存写入。旧夹具显式禁用 Redis 会产生 `priority.cache_update_failed`，不能拿无依赖环境证明过程正常；当前没有 mock 该缓存写入或过滤其错误。

`tests/queue_process_hooks.py` 的 `QueueProcessMixin` 只在逐测试方法外围建立采集上下文，不把整个 test 宣称为工具调用。真正的 start/end 分别围绕原 `turns.claim/finish`、`media.claim/submit`、两个队列 enqueue、`db.enqueue`、`admission.check`、直接调用的 API message、心跳启停及原 EXPLAIN。全部原函数仍实际执行；嵌套的同一组件调用在父操作内采集原日志，不冒充多个独立提交。没有模型、Agent、供应商、云沙箱或远程模板执行，`direct_tools` 在本专项只表示直接组件操作。

每个 case 使用自身实际本地执行 ID；具体 turn/job/conversation 的原运行日志继续保留原身份。领取返回值还与本 case 创建的会话及 SQL 权威比对，原 lease 只在内存检查唯一性，不进入日志。线程池中的每次实际组件调用绑定对应 case 上下文；真实心跳线程继承 `copy_context()`。并发仍是原 12 线程导演领取、10 线程媒体入队／8 线程领取、12 线程 API 准入；没有用日志锁串行化 SQL。

实例内 `collector.feed` 与 `_emit` 共用 `RLock`，只保护日志行及采集器 buffer/hash；不持锁调用业务函数。最终每 case 至多 20 个实际操作，低于公共 32 调用预算；公共 runner、collector 和 hook 的预算及语义均未修改。

100 条内部回调在一个明确批次中真实调用原 enqueue，记录实际返回数量和唯一 ID 数；再用本 cid、`LIMIT 101` 一次读回全部原 key→id 精确比对，不固定输出 100 或补发回调。其余幂等重放与 changed payload 拒绝仍保留原断言。新增收尾检查只查本 case 创建的最多 16 个 cid：turn `LIMIT 257`、job `LIMIT 65` 均有哨兵拒绝，外部 attempt/allocation 按这些原 cid/job ID 查询 `LIMIT 1`；不扫生产或其他测试库。

三项路径断言实际检查调用记录、原 owner/turn/job、重复 dedupe 与领取 lease，以及 SQL 中无 provider/allocation，返回测得计数。原业务断言先全部完成才能发完整 claim；原 subTest 失败也显式阻止成功 claim，unittest 最终业务记录独立保留。纯 EXPLAIN case 只证明实际 SQL 访问路径及原索引断言，不声称运行了任务或验证模型工具选择。

## 精确负向政策

`DEFAULT_POLICY` 和 `POLICIES` 均为 `ast.literal_eval` 可读字面量，由发布负责人按原 selector 注册；本改动不修改正式 manifest。

| selector | 实际故障及独立信号数量 | 预声明数据和恢复依据 |
| --- | --- | --- |
| `test_all_sources_derive_owner_and_replay_is_idempotent` | 6 个 source 的同 key 改 payload，6 个真实抛出终态 | 仅原 `ValueError('Input idempotency key already used')` 标 `queue_input_key_conflict`；每次 result_count=0，原第一次／重放 ID 相同且 owner 正确 |
| `test_media_admission_uses_task_owner_without_join` | 1 次账号限额拒绝，原事件+抛出终态共 2 条 | 实际 limit=1、返回 429；原查询数=2、无 JOIN 断言不变 |
| `test_expired_queue_rejects_but_old_running_does_not` | 1 次原排队超龄拒绝，共 2 条 | 实际 total=1、返回 503；同原任务改 running 后真实受理检查成功 |
| `test_internal_callbacks_do_not_consume_external_queue` | 1 次外部账号限额拒绝，共 2 条 | 实际 limit=1、返回 429；原 100 个内部回调逐 ID 核对，已受理媒体完成仍能入队 |
| `test_multi_api_competition_keeps_global_and_owner_bounds` | 12 个竞争请求中 7 个真实拒绝，原事件+抛出终态共 14 条 | 每条对应 1 次实际调用；保留原 reason、limit、total、实际 429/503；原 SQL 确认只提交 5 次、每 owner≤2、只留下 5 个 queued 事件 |
| `test_sandbox_cleanup_and_expiry_rules_preserved` | 1 个原到期 job 的失败回执 | 仅准确 job ID 的 `job.result.prepared/status=failed` 绑定 fixture 分类；实际 SQL 同时确认原 `result.error` 的 code=`queue_wait_timeout`、phase=`admission`、retryable=true、side_effect_state=`none`、reference=原 job ID |

共 27 个明确负向信号。`fixture_queue_rejected/admission` 与 `fixture_queue_deadline/queue` 是隔离夹具分类，不伪称产品日志已提供此错误码；后者不是原持久 Failure 的 admission phase。标签仅绑定准确失败事件／admission 调用，正常回调与其他错误不得继承豁免。未知异常保持原事件并使 gate 失败，不按整个 suite 忽略错误。

## 独立验证和保留记录

最终私有报告 `.data/source-migration/v6-queue-process-hooks/reviewed/report.json`：28 业务、28 过程均 passed，3.989 秒，638 条 observations、183 个组件操作／366 条工具事件，27 条预声明负向信号，missing=[]。完整原输出 348709 字节，SHA-256 `72e087ea5759f5d1b6c2c10cafc664612d2e319074d60aeb1fbe29b6e8c799fa`；独立 runner 按原字节重新采集，每个 start/end/断言引用均核对原行 SHA。原始文件由 runner 保存在该目录下的 `raw/` 私有子目录；单次 1 MiB、120 秒上限，没有截断。

`imported-fixture-regression.log`：`check_sql_scheduling.SchedulingSQL` 原 17 项通过，4.403 秒。该 suite 复用 DirectorClaim 的 conversation 等夹具，新增身份记录使用局部字典初始化，保持借用方法可用；没有要求调用者继承本 hook。此 17 项只记本次业务兼容回归，不升级为过程 gate。

`first.raw.log`、`independent/report.json` 保留首次新 hook 的结果：业务 28 通过、独立过程 27 通过／1 失败。原因是过宽的测试故障上下文错误标记正常接续日志；已收窄到准确失败事件，并提供自有 Redis。`independent-final/` 与 `release/` 保留随后通过但尚未完成独立 review 加固的版本；最终 `reviewed/` 包含共用采集锁和持久错误五字段断言。没有覆盖任何早期失败或原 r3 needs_review。

安全复现入口：私下加载数据库凭证并设置数据盘 TMPDIR/XIAOBAI_DATA 后运行 `PYTHONPATH=.:tests:dsh-worker:edit-worker .venv/bin/python tests/run_mysql_queue_checks.py`。必须使用这个创建／销毁自有库的入口；13307 是本机正式 MySQL 映射，端口本身不代表隔离。过程复核使用原 28 selector、上述 POLICY 与公共独立 runner；不另启业务服务，不调用云。

## 发布范围

仅测试脚本、独占 hook 和本文档；产品、正式 manifest、公共采集器均不修改。不需要生产 DB 迁移、服务重启或云重跑。由发布负责人统一注册政策、提交部署测试代码后，按全量分组继续执行；本证据不代替其余 needs_review 或任何真实付费验收。
