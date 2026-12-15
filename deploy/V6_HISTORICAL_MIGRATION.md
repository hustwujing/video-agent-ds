# V6 历史迁移阶段与准确校验

本修复保留历史升级链，且不将它伪装成当前 V6 完整升级。生产 V5→V6 仍按独立分镜、研究选择等迁移步骤执行；本轮只有隔离测试，没有生产迁移、提交或部署。

## 阶段边界

`migrate_final_protocol.install_structure` 不执行新建库 schema 中任何 `runtime_protocol_state` ready 种子，也不创建 V6 分镜/研究四表；已有合法 V6 标记整行保持不变。历史安装继续验证原列与全部原业务表摘要，包括 `interaction_gates`。不得为了旧测试通过而删除业务表或卡片控制字段的摘要。

`migrate_v4.install_discovery_structure/apply` 只调用 `verify_offline_v4_stage`。该验证器要求真实离线维护排他权限，验证固定历史表、生成表达式、触发器；完成检查还验证准入/SQL 边界结构和唯一 `v4=ready`。部分 DDL 或 `v4=migrating` 不能通过完成检查。历史 CLI 输出明确 `migration_scope` 与 `current_runtime_ready_verified=false`。

`v4_schema.verify/require_ready` 在线严格检查保持不变：全部当前表、索引、触发器与两个协议标记都必须匹配。无旧运行兼容开关。历史阶段完成后，独立执行 `migrate_storyboards`、`migrate_research_selection` 等适用 V6 步骤；只有最终当前运行校验通过才能进入服务发布。实际发布仍需检查全部专项迁移，不应仅凭这两个脚本推断其他协议完成。

## 研究迁移允许变化

`research_migration_guard.ExactChanges` 在真实投影前固定准确目标集。原 MySQL 和正式完整快照保持权威；一次性 SQLite 仅保存 hash、数值身份和计数。

| 原始集合 | 仅允许的变化 | 额外校验 |
| --- | --- | --- |
| 未删除 pending/refreshing、含准确 research token 且未绑定新 group 的原卡 | expired、清刷新 job/turn、mtime | 原 content/response/revision、owner 关联和所有其他列摘要不变 |
| 同 gate 与 conversation 的实际 active interaction 素材引用 | active→0、released_at、mtime | 仅启用既有素材同步时；无关引用不能释放 |
| 有实际释放量的 item/version usage | active_count 减准确释放数、mtime | retained_count 等其他列不变；零释放行所有列包括mtime不变 |
| 所有非目标原行/其他业务表 | 无变化 | 完整原列摘要、行身份与数量不变；仅既有通用维护规范定义的控制租约排除继续沿用 |

允许的时间必须在本次数据库时间窗口内。缺原行、额外行、原计数不足、缺准确 usage、错误释放量、无关控制字段变化均拒绝。诊断包含表、原数值行或item/version身份、mode、计数或期待/实际hash；不含正文、素材地址或签名URL。准备阶段失败为未产生迁移业务副作用；投影已提交后校验失败明确已有副作用，不能假称rollback撤销先前批次。

全部原列检查完成后才写 `research_selection_v1=ready`。旧 ready 种子不会绕过该路径。已提交的新派生行及被准确失效的旧卡保留，不自动硬删；异常关闭时保持停写，依据正式快照恢复或明确原因后重复准确迁移。

## SQL、磁盘与恢复边界

- 维护期 MySQL 每批 `id > cursor ORDER BY id LIMIT 100`；原卡先只查三个 JSON 字段的字节长度与 2048 字节固定列预算，单行最多 1 MiB、整批最多 8 MiB，再取正文。两个素材控制表只有有界标量列。无逐行 MySQL 回源。
- 旧卡每批最多 2 个读往返，其他控制表每批 1 个；每批事务在返回行前关闭，随后才做 SQLite/磁盘 I/O。维护排他屏障持续持有，不跨批持有业务行锁。原通用逐表业务摘要流式读取另计，不伪称全库扫描为常数成本。
- SQLite 4096 字节页、65536 页硬界即 256 MiB；页缓存 4 MiB。固定主键点查、流式主键顺序读取、COUNT/SUM 和 LIMIT1 扫描，未引入历史规模内存排序或 JOIN。全索引聚合/扫描仍受临时磁盘界约束，属于停服维护成本，不进入在线容量预算。
- 索引文件在私有临时目录、权限0600，不写 content/response。正常和可捕获异常清理；进程硬退出可能留下有界临时文件，后续不复用它。正式快照及 SHA 不随临时索引清理。磁盘满、OS 创建失败、超字节预算或进程中断不能写ready；写者必须保持停止。
- DDL/SHOW/SET 与无表 NOW 属明确维护或元数据操作，不能伪造业务表 EXPLAIN。MySQL查表与SQLite查询分别采集真实执行计划；私有审查文件按准确 inventory key/function/source/dependency hash 绑定。SQL修改后必须重审相应证据。

恢复沿 `maintenance.restore_into_empty` 写空隔离目标库，核对正式原始快照 SHA 和所有原业务列。不得通过删除原库表、丢弃历史卡、批量忽略控制差异或采用临时SQLite重建权威来恢复。

## 验证记录

2026-12-15，迁移工作树使用独占隔离 MySQL 数据库验证：

- `check_v6_research_migration` **16项**业务与统一过程gate通过，覆盖准确旧卡选择/跳过、歧义、重复、空库快照恢复、结构漂移、准确引用释放、无关状态/revision/response/刷新指针/mtime篡改、错误计数与无关释放、SQLite满、创建失败、正文行/批上限，以及真实子进程在投影后以73退出并重启；205条旧卡跨100行keyset验证本地摘要时SQL事务已退出。
- `check_v6_historical_migration` **6项**业务与过程gate通过，覆盖历史阶段完整原列保护、V6外置、种子禁止、合法现有标记保留、离线权限、部分阶段拒绝和旧链无关控制篡改。
- `check_v4_migration` 与 `check_remaining_db_risks` **25项**业务回归通过。旧套件不冒称全部已有独立过程hook。

私有过程报告为 `.data/source-migration/check_v6_research_migration-hooks.json`、`check_v6_historical_migration-hooks.json`；旧回归日志为 `historical-stage-regression-final.log`。过程策略保留实际错误原因与次数，不将故障注入删掉或误当成功。实际 SQL/SQLite 计划与源绑定审查位于 `.data/source-migration/v6-historical-sql/` 和 `v6-historical-stage-sql-review.json`。

额外实际SQL/SQLite观察器重跑同 **47项**全部通过，**52个确切SQL调用点均真实执行**，包括满100行批量摘要写入。两条历史nullable列回填额外真实执行/EXPLAIN验证为PRIMARY全索引扫描；文档保留停写维护成本，不冒充在线常数查询。

这些是隔离依赖及实际本地进程证据，不是线上迁移结果、付费模型端到端证明或十万用户认证。生产原始形状、维护空间、备份、停写、空库恢复和最终启动验证仍属于发布门槛。
