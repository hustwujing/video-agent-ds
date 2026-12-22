# 直连积分账本离线迁移

基线 `9ece206`。[迁移脚本](../../scripts/migrate_credit_ledger.py)单独读取[四张积分表](../../shared/credit_schema.sql)、[供应商成本表](../../shared/provider_cost_schema.sql)和[直连绑定表](../../shared/direct_execution_schema.sql)。补齐缺表，允许仅对未投产的空直连绑定表增补审核拒绝索引，保留既有身份、在途和历史。脚本不会发放积分、确认报价、启用线路、调用供应商、启动写服务或改写原任务。迁移验收与线上开通分开记录。

## 停写前预检

按[部署清单](../../docs/checklists/deployment.md)、[数据库清单](../../docs/checklists/database-change.md)及[积分门禁](../../docs/checklists/credit-integration.md)记录目标提交、配置备份、运行服务、写入方和外部任务。使用部署根目录、同一版本虚拟环境及受信管理进程，显式设置 `XIAOBAI_DB_NAME`，核对 `XIAOBAI_DB_HOST`、`XIAOBAI_DB_PORT`、`XIAOBAI_DATA` 与目标环境。通过受控环境注入管理账号，禁止打印凭证、把密钥写入命令或提升服务账号权限。

```bash
python -m scripts.migrate_credit_ledger --preflight
```

- 预检和 `--verify` 仅使用连接私有临时表验证规范 DDL。检查 V4 就绪行、维护域、相关宿主表存在和引擎。核对完整宿主协议仍需执行项目既有启动检查。
- 维护账号需具备 MySQL 全局显式 PROCESS、SELECT、EVENT、TRIGGER、CREATE TEMPORARY TABLES、CREATE、DROP、INSERT、UPDATE、ALTER、CREATE ROUTINE。开启 binlog 且未信任函数创建者时需 SUPER。预检不能证明可恢复其他 DEFINER 的对象，必须由隔离恢复实证。不得放宽全局安全设置。视图、事件、未知例程或不可见的例程定义须先处理。
- `missing` 列出缺表。MySQL 将三个文件分别编译成临时表，逐一比较 SHOW CREATE TABLE，校正临时名及其生成的 CHECK 名，仅忽略表的当前自增计数。唯一键、索引次序、列、精度、排序规则、注释、CHECK 或目标表触发器异常均拒绝。已有部分表时，任何一条记录含归档都会阻止自动补表，先审计有无丢账。六表齐全时允许带数据复检。
- `upgrade_policy=true` 仅适用于精确匹配上一版 DDL 且零行的绑定表。停写、全库备份并在新空库恢复校验后，在同一条原子 ALTER 中增加可空的 `policy_refusal` 和普通索引 `ix_direct_policy_refusal`。只要存在原记录或其他结构差异即拒绝升级。空表前后单独核对完整 DDL 和零行，业务摘要排除该空表的列名。成功后 `upgraded_policy=true`、`upgrade_policy=false`。中断时保留停写和原备份，重做预检，回退由隔离恢复快照验证后切换，不手动删除索引或原记录。
- `outstanding` 只报告是否发现排队、运行、会话有效租期、供应商在途和沙箱清理身份，含已归档记录。按原任务核对取消、超时、未知回执、失租、清理、待交付及未结积分，记录接管人和恢复路径。不得据此清队列或重新提交。活跃标志可能因时间推移变化，不作为账本摘要。
- 核算数据盘、MySQL 表空间、binlog 及副本余量和恢复时长。除压缩快照还需同实例完整第二份库、索引、写日志和余量。确认隔离库的复制策略、访问控制和删除权限。演练最长 3600 秒，备份和原表校验另计。容量、复制或授权不满足时停止。

## 停写、备份和验收

停止所有主机上的写服务、守护拉起、计划任务及绕过 shared.db 的 SQL 客户端。记录停写状态和在途任务清单。选择受控数据盘上尚不存在的新私有目录，显式设置 `CREDIT_BACKUP`。每次执行更换目录。

```bash
python -m scripts.migrate_credit_ledger --apply --backup-dir "${CREDIT_BACKUP:?}"
python -m scripts.migrate_credit_ledger --verify
```

1. [maintenance.offline](../../shared/maintenance.py) 检查本机服务，持有独占文件锁、按库 GET_LOCK 及带续租的全局维护屏障，等待 SQL 客户端排空。锁内重新预检。严禁绕过锁手动执行三份 SQL。
2. 生成私有快照 `database.jsonl.gz` 和 `manifest.json`。复核解压逻辑 SHA-256、逐表行数。按主键流式计算全部非生成业务列摘要，包含原会话租约和撤销字段，仅排除有心跳的维护表。记录触发器和存储过程元数据摘要。备份目录权限 0700，内容视同生产数据。
3. 仅在成功新建的随机 `xiaobai_claim_check_cr_` 加 18 位十六进制后缀的空库中，由独立子进程验证文件 SHA-256、恢复表、数据、触发器及协议过程，复核逐表行数、业务、目标结构及对象摘要。子进程独立切换库名，原维护心跳保持原库。回收本次创建的演练库。保留 `rehearsal-target.txt` 与 `restore.sha256` 供核查。
4. 再核对方案、DDL 文件及维护权限，每次 DDL 前检查租约。依次执行已批准的空表升级和缺失表定义，元数据锁等待上限 5 秒。复检六表精确结构、新增表为空、原业务与对象摘要不变。核对退出码和 `credit-migration.json`，三次摘要 `before_sha256`、`restored_sha256` 和 `after_sha256` 必须相同，`--verify` 必须报告 `missing=[]`。保留命令结果、提交和证据目录于受控运维记录。
5. 按发布清单核对旧消费者隔离、运行账号、审批冻结与入队同事务、失败解冻、交付核销和独立到期对账。逐一验证服务、任务接管、配置与实际工具路径。未取得接线和线路门禁证据不得放量。已启用计费时须另做余额、流水、订单及供应商凭证业务对账。

## 中断和回退

| 故障点 | 必须执行的恢复 |
| --- | --- |
| 排他失败、校验失败、备份损坏、演练超时、租约丢失 | 保持写服务停止，保留所有证据。维护上下文退出会释放屏障，不能依赖屏障持续停写。检查原任务及锁后重做预检。 |
| 进程强杀、网络中断、DDL 回执未知 | DDL 隐式提交。先核对当前结构、在途任务和原摘要。正常退出会清理演练库，强杀后可能遗留，须由 DBA 依据目标记录与建库成功证据确认归属后独立处置，禁止按前缀批删。确认仅留下规范空表后换目录重跑。 |
| 结构漂移、部分表非空、原数据摘要变化 | 禁止自动覆盖、删表或重放。停写调查，使用已验证快照在另一个空库演练恢复并比对，复核新流水、供应商迟到证据及引用后由负责人决定恢复。 |
| 应用回退 | 保留新增表及备份。切断新确认，先处理已冻订单、未知提交、待归档与成本核查。旧版本不能接管直连身份时保持对应通道关闭，保留兼容恢复消费者。 |

## SQL、容量和隔离证据

| 位置 | SQL 路径、上界和放大 |
| --- | --- |
| preflight、_admin、_metadata、_check_table | 元数据依库名和固定表名查询，最多 16 张相关表。权限最多 128 行，视图及事件各 1 行，过程最多 2 行，触发器 257 行哨兵。维护域与 V4 走业务唯一键。每张目标表一次临时编译和规范 DDL 读取，已存在则读取真实 DDL。部分表检测每表最多一条，含软删除。 |
| PROBES | 5 条 LIMIT 1 存在性检查，分别使用 turns.status、media_jobs.status、conversations.lease_until、provider_attempts.state 和 sandbox_allocation_attempts.state 的覆盖索引。只查首列区间，无大字段、排序、跨业务 JOIN 或深分页。 |
| _proof、snapshot、restore_into_empty | 仅离线全库扫描。列元数据 8193 行哨兵。原表按主键流式摘要两次，备份读一次，演练按行恢复、按表核数并再做一次摘要。成本随原库历史总量和字节增长。单次运行仅一个演练进程，原锁、续租、演练锁和操作连接独立。 |
| _authority、apply | 逐次检查 global 唯一键，最多六条串行建表语句。无在线流量、无业务行写入、无 Redis 或队列放大。十万到达仍须由入口限流及分批准入，维护期间不得将请求积压到数据库。 |

[隔离回归](../../tests/check_credit_migration.py)使用本机 MySQL、合成数据及自行新建的随机库。由受控环境提供 `MYSQL_ROOT_PASSWORD`、本机 `XIAOBAI_DB_PORT`、私有工作目录和 INFO 日志。统一调度器依据[独立故障清单](../../tests/visibility_fault_catalog.py)按 `tests/check_credit_migration.py -v CreditMigration.<selector>` 运行 20 个场景。校验原表和维护域、唯一键和金额约束、触发器与视图、部分表非空、写入连接与维护锁竞争、备份清单及数据摘要、真实恢复、重复迁移、首表后屏障失效与续跑。五个存在性探测执行 EXPLAIN，供应商样本含 10000 条已完成记录和 1 条归档未知记录，要求 EXPLAIN ANALYZE 读取一条。

每项核对所属随机库、真实 SQL 和断言。父进程清除继承的 BOSS、AWS、Boto 配置，隔离 SDK 会话并要求 SDK 和传输层对象请求数为零。恢复子进程继承清理后的环境并禁用元数据凭据。涉及恢复的四项还核对原脚本的解释器、命令、影子库身份、退出码、恢复摘要及影子库回收。测试期间分流原始 stdout、stderr 至私有 `.data/credit-restore-evidence/`，每路上限 64 KiB，原始字节与摘要须完整。仅文件校验和损坏场景允许退出码 1，必须匹配源文件、行号、语句、完整堆栈和 `RuntimeError: Backup checksum mismatch`，禁止放宽为任意恢复失败。其余异常、额外输出、超时及证据缺失均不能通过。

另验证[项目原备份恢复回归](../../tests/check_remaining_db_risks.py)的 FinalProtocol.test_backup_restore_preserves_final_schema_rows_and_triggers。以上范围仅覆盖隔离环境，生产数据规模、停写时长、十万用户并发和真实服务恢复须另行验收。

### 首次启用前检查

本次批次摘要包含视频审核身份，图片项也带空字段。首次切换前和停写后两次，按 ix_approval_status 检查在用 pending、approved 审批（最多 4096 项，多取一项检测超限），发现 direct_batch、任何冻结明细或非空 direct_execution_bindings 均暂停切换。保留原单，先核实交付和积分，不重签旧授权。此空表门槛仅适用于未开通过的首次切换。

同次停写窗口，在备份恢复演练后，单独核验 material_export_transfers 的 local_ref、local_upload_id 和 local_pending 三列。列定义与规范相同而注释过期时，仅用原类型和默认值更新 BOSS 暂存说明。显式指定 INPLACE、LOCK=NONE，结构漂移、无法原地执行或数据指纹变化时保持停写。字段继续对应原有导出暂存对象和清理回执，没有搬移素材或重写引用。
