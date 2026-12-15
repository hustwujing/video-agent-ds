# 准入报告式对账

准入核查发现差异、查询超时或超过扫描上限时，只输出包含原因与有界数据的 ERROR，不阻断类别、不自动修正计数、不污染素材索引状态。旧 `queue_corrupt:*` 行保留，但 `admission.check` 不再读取；正常账号／全局数量、等待时长、外部在途及直接读到负数时的原保护保留。正数漂移仍可能使正常容量判断偏大或偏小，这个策略不等于修复漂移或证明容量仍准确。

## 调度与并发契约

两个相同配置的 material-indexer 各运行一个独立诊断线程，与 Milvus leader、重建和素材 usage 分批巡检无调用关系。没有额外服务、Redis 键、任务执行额度或供应商请求。

`admission_audit_control` 的 global 行保存每次随机 token、类别、租约和跨类别间隔；`admission_audit_results` 固定六类（五个业务类别和 invalid）保存到期时间、状态、最近开始／结束／成功时间、连续失败次数和报告。索引按到期顺序选一类；成功等待一天，失败默认 60 秒指数退避至一小时；不同类别之间至少 5 秒且释放连接，调度轮询默认 30 秒，因此实际间隔可能更长。持续失败类别退避，不挡住其他到期类别。

同一 MySQL 会话先取得以数据库名摘要隔离的 GET_LOCK(...,0)，然后短事务领取，再用该会话执行只读快照，最后短事务按原 token 和未过期租约提交报告。会话锁不随事务提交释放，保证旧执行者即使租约过期也不会与新快照重叠；连接退出或进程死亡释放它。丢失连接不在新连接续读旧快照。租约只允许当前执行者发布结果；旧结果丢弃、不得更新 last_success_at。执行退出导致的 running 在下次有权接管时记 incomplete/executor_lost 并退避。所有等待均在连接关闭后进行。

对账错误只影响独立线程。调度数据库不可用时记录脱敏 ERROR，在进程内指数退避；能写数据库的类别失败将退避持久化。诊断日志不授权任何业务写入、自动修复、额度释放或外部重放。

## 一致性、SQL 和资源边界

| 路径 | SQL 范围／索引 | 事务与并发 |
| --- | --- | --- |
| `admission.check` | 原 category/owner 唯一计数、原队列最老时间端点和 provider 有界未决查询；删除旧阻断标记的唯一键读取 | 原全局计数行锁、账号／会话协议及触发器不变，热点少一次 SELECT |
| `admission_audit.read_category` 实际任务 | turns 的 ix_turn_queue 按 status/source/is_deleted 十个精确前缀 UNION ALL 流式合并，media_jobs 使用 ix_media_admission_age；五类白名单，queued/running、未删除；整个子查询统一 LIMIT 100001 后 GROUP BY owner | 每类一个 RR WITH CONSISTENT SNAPSHOT READ ONLY，最多 100001 活动权威记录，聚合最多同等 owner；不读取已完成历史，不加业务锁 |
| 同类计数及非法类别 | 生成列 audit_category：合法值保留、其他归入 invalid；idx_queue_admission_audit(audit_category,active_count,category,owner_id)，只取非零，LIMIT 100002 | 与实际任务同一连接同一快照；至多 100001 合法非零计数（账号＋全局），多一行为越界探针；invalid 只检查错误类别的非零计数 |
| `claim` | singleton 唯一键锁一行；固定六类 due 索引候选取一行，类别唯一键更新；失联旧类别最多再更新一行 | 短事务 control→category 顺序；不锁任务、账号或业务计数。状态表只有迁移插入六类，正常路径不增加行 |
| `finish` | singleton/token/expiry fence 一行，category 唯一键一行 | 先锁 global，验证期限，再提交报告和下一次执行时间；重复、迟到结果不能发布 |
| schema 验证／迁移 | 固定两表 metadata、固定列／索引／六类别，不访问业务内容 | 迁移全局停写＋维护屏障，DDL 前拒绝已存在但不同的形状；仅新增两表、一列和一个索引 |

任务状态和 queue_admission_usage 由既有六个 InnoDB 触发器在一个事务提交或回滚；insert/update/delete 及 owner/category/source 变化不改协议。每类别的任务与计数只用快照读，不用 FOR UPDATE/current read，也不在中间 commit。不同类别不需要共享一个长快照。超时本次结果 incomplete，下次从头核查该类别，禁止跨快照拼接。

这仍是有界的单类别完整活动核查，不是小批增量或 O(1)。聚合派生表及有限内存比较允许读取这最多十万活动集合，不能推广到 API 热路径。默认每 SELECT 最大执行 2 秒，驱动沿用连接／读写超时；租约 60 秒只限制结果发布，不冒充精确墙钟取消器。内存最多活动 owner 字典及 100002 条计数行，报告最多十条差异；默认两线程各至多一个短期连接，集群实际快照至多一份。新生成索引随原触发器计数更新，增加一棵二级索引写放大，无新增独立计数器。

## ERROR 原因与数据

事件名 `admission.audit.failed`，级别 ERROR；完整成功为 `admission.audit.completed`，过期结果仅 `admission.audit.discarded`。结果先持久提交再记录完成日志。

- `category/phase/reason_code/reason` 区分账不平、越界未完成、SQL／连接异常、原执行者退出。
- `task_count/recorded_total/total_delta/checked_counter_rows/mismatch_count/duration_ms` 明确实际任务、记录全局数、记录减实际、读取计数行、差异数量和耗时。
- `differences` 最多十条，包含 category、owner_id、scope、actual、recorded、delta、reason；reason 区分 missing_or_zero_counter、extra_counter、negative_counter、count_mismatch、invalid_category，`samples_truncated` 标记截断。
- 越界数字只表示读取下界，totals_complete=false，recorded_total/total_delta=null；查询未完成不能输出“已确认漂移”。数据库失败保留 errno、异常类型、最多 280 字符脱敏原因，禁止凭证、完整 SQL 或业务正文。
- `consecutive_failures/retry_after_seconds/action=report_only/admission_blocked=false` 说明连续失败、下一次间隔及不会阻断／自动修复。

诊断报告只保存在内部 SQL 和日志，不加入用户错误、任务终态或前端。最近成功时间长期不变可作为运维检查依据，不默认接入新外部告警或发消息。

## 迁移、部署与回退

1. 合并其他窗口最新提交，运行专项及受影响回归、配置文档／SQL 审查门禁、同负载容量对照；提交推送并核实确切远端 commit。
2. 部署前检查 queued/running、租约、provider/model 未决、sandbox cleanup、导出／转存；等待可结束业务。备份代码、正式配置和 Nginx，执行 nginx -t。
3. 停所有 SQL 写服务，获取 maintenance.offline 本机锁、MySQL advisory lock 和集群停写屏障。完整备份并空隔离库恢复演练，记录原列摘要。
4. 执行 `scripts/migrate_admission_audit.py`，验证重复执行及全部原列摘要不变。原六个计数触发器、历史标记、业务计数和旧原始行均不改；新增两表和 audit_category 生成列／索引。v4 启动门检查新结构及调度种子。
5. 同步已推送 commit，所有同类服务配置一致；前端未变，不改不可变目录。按现有依赖启动，检查九个服务、配置和 HTTP，观察六类独立结果完整核查成功。线上只做报告式只读核查，不注入错误计数。
6. 回退先停写并同步已备份旧代码／配置，新增表列索引可保留（不删除）；旧代码会恢复读取历史阻断标记，须明确这一行为变化，不能随意清除标记或修改原计数。

## 验证记录

专项集合 `tests/check_admission_audit.py` 使用真实隔离 MySQL、多连接和进程故障，登记为 real_dependency_with_fault_injection；没有供应商付费调用。覆盖同快照并发更新、触发器回滚与分类变更、历史标记不阻断、正常限额、差异数字、脱敏／截断、真实 SQL 超时、双实例／失租／进程退出、持久退避、素材批次隔离、迁移可重入与形状漂移拒绝。专项 21/21、调度／迁移回归 30/30、容量配置 11/11、Indexer housekeeping 3/3、目录单测 4/4。受影响集合最终 原受影响集合 211 通过、1 条原有自排除跳过，另补 1 条对话历史范围回归通过；首轮因测试环境缺少受控 model/harness/bucket 与 CLI 路径导致的 20 失败，修正私有测试配置后相关五个 suite 共 63 case 全通过，保留首轮记录。

同主机顺序对照 1781a32 与候选：各 100000 用户同时到达，均 3 个初始准入、99997 个有界 503、首批 3 完成后 1 个后续任务进入，4 个真实 Chromium 页面通过，无网络错误及残留活动标记。总时长分别 61.293／62.452 秒；仅一次共享主机试验，不把时间差声明为性能提升。候选两个审计线程使用更紧的 1 秒 poll/gap、60 秒成功间隔，六类完成一致。执行器与供应商为受控夹具，没有付费上游可用性证明。

历史规模验证独立于到达测试：分别在 10 万 completed media／turns 和 10 万零计数下核查 1 个活动任务、2 条非零计数。发现原 turns 多 IN 条件可能全覆盖索引扫描，已改成十个精确前缀的 UNION ALL，整个合并统一 LIMIT。新回归同时覆盖十种活动 status/source 和超限探针，验证实际叶子读取数。有界派生表可显示 ALL，但它只扫描 LIMIT 后物化集合；无跨业务表 JOIN。

可审阅证据：[执行计划](db-audit/ADMISSION_AUDIT_PLANS_20261215.json)、[验证及容量对照](db-audit/ADMISSION_AUDIT_VALIDATION_20261215.json)。发布结果单独记录，目录登记不等于通过。

全量回归中的 RM-DEPENDENCY-002 保留原 case 身份，更新为历史 queue_corrupt 标记不阻断准入、不删除原证据；同时在隔离事务注入负数计数，必须明确拒绝，回滚后正常恢复。旧“只要历史标记存在就拒绝”的断言已随报告式契约替换，未放宽实际负数保护。
