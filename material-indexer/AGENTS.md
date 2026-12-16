# 素材 Indexer 开发约束

本文件适用于 `material-indexer/`；核心索引逻辑位于 shared，跨目录修改也要读 [shared 约束](../shared/AGENTS.md)。先读[根约束](../AGENTS.md)与[统一规范](../docs/CODING_STANDARDS.md)，重点参考[分布式协议](../docs/standards/02-distributed-protocol.md)、[存储与素材](../docs/standards/10-storage-materials.md)。

## 职责与入口

- [main.py](main.py) 管生命周期；[shared/material_indexer.py](../shared/material_indexer.py) 管 MySQL 租约、构建、发布和对账；[material_search.py](../shared/material_search.py) 适配 Milvus。
- 两个完全相同的实例竞争 leader，未持租约的实例 standby。MySQL 是权威，Milvus 是可重建投影。
- 当前通过定时查询 revision/change 水位发现变更，没有 binlog/CDC 订阅。

## 必守协议

- revision、change 边界和投影必须来自一致 SQL 快照；远端 Milvus 操作不持 MySQL 事务。
- 每次构建使用随机唯一候选。校验数量、摘要和样本后，以原 lease CAS 发布 SQL 物理 collection 指针。
- 平时增量支持新增、修改和删除，确认后凭原 lease/collection/cursor CAS 推进公共 MySQL applied_change_id。默认每 7 天全量，先捕获一致性 base_change_id，校验后原子切换并从该位置追增量；alias 只作辅助入口。
- 增量行使用逻辑键/item/version 的不可变物理主键，删除带版本上界，检索按 SQL 当前版本/hash 校验；迟到旧写不能覆盖新版本。旧 collection 过查询宽限后卸载，失败候选有界接管回收，详见[生命周期](../deploy/MEMORY_LIFECYCLE.md)。
- 失去租约的执行者不能发布；不能靠“调用前检查一次 token”代替外部迟到写隔离。
- 引用计数扫描只发现候选；修复前锁 version usage 并重数真实引用，不能覆盖并发 pin/release。
- 后台准入对账使用独立线程、SQL 调度租约和同连接会话锁；漂移或查询失败只记录有界 ERROR，不阻断类别、不污染素材索引状态；登录过期凭证清理有批次上限，不扩展为请求路径清历史。

## 验证与排障

- 运行[素材架构检查](../tests/check_material_v2_architecture.py)、[前轮 SQL 回归](../tests/check_db_standardization_regressions.py)和[专项故障回归](../tests/check_remaining_db_risks.py)。真实 Milvus 用专项脚本的隔离 collection 模式。
- 真实 Milvus 测试只能使用随机独立 collection/alias，并只清理自己的测试对象；不得切换业务 alias 做实验。
- 排障先看 leader lease、release/applied revision、active_collection、rebuild_requested、count/checksum 和 process heartbeat；索引失败不能回退成全表 LIKE 或本地整库搜索。
