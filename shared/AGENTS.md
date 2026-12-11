# 共享协议与基础组件开发约束

本文件适用于 `shared/`，被多个服务共同调用。先读[根约束](../AGENTS.md)与[统一规范](../docs/CODING_STANDARDS.md)，重点参考[架构](../docs/standards/01-architecture.md)、[数据库](../docs/standards/03-database.md)、[租约](../docs/standards/02-distributed-protocol.md)、[配置](../docs/standards/06-configuration-capacity.md)。

## 职责与入口

- [db.py](db.py)、[turns.py](turns.py)、[media.py](media.py) 管事务、事件和任务；[director_queue.py](director_queue.py)、[admission.py](admission.py) 管投影与准入。
- [materials.py](materials.py)、[material_cache.py](material_cache.py)、[library_paths.py](library_paths.py) 管素材版本、引用和缓存；[runtime_config.py](runtime_config.py) 是数值配置唯一来源。
- 领域函数供 API/Worker 调用，不反向导入路由、界面或服务 main。服务特有的编排留在对应服务目录。

## 必守协议

- 改 shared 必须列出受影响服务；不能只验证一个调用者。状态、事件、计数、引用的原子性与统一锁顺序要一起审查。
- `db.tx` 只在 commit 后发送唤醒；`db.connect` 的共享维护锁与 SQL 预算必须在所有退出路径释放。
- SQL 变更同步 schema、索引、迁移和逐条审查证据；新增表遵守主键／审计规范，INSERT 显式列名。
- 优先提示由 `priority_cache.py` 在提交且释放 SQL 连接后更新；账号等级与各任务成员独立，版本保护迟到写，缓存缺失不回源。队列新增类别投影继续与原计数同事务维护。
- Redis、Milvus、SQLite 仍为派生设施；不得在故障时改变持久权威或引入第二套任务状态。
- 精确素材版本、active/retained 引用与 GC 相互约束；不能以缓存缺失或容量不足为由删除原件、清除引用或换用新版本。
- 新配置同步生成器、示例、说明和启动校验；同角色预算统一均分，不能按实例身份分余数。

## 验证与排障

- 先选受影响的 [test_*.py](../tests/)；涉及任务／锁使用[隔离队列检查](../tests/run_mysql_queue_checks.py)，涉及素材和维护使用[专项回归](../tests/check_remaining_db_risks.py)。
- SQL 写测试先创建受控隔离库；只读一致性检查使用[对账脚本](../scripts/audit_db_projections.py)，修复按[维护入口](maintenance.py)停写执行。
- 变更报告区分 API 热点、后台对账和离线扫描，给出索引、最坏规模、事务时长和并发；静态计划不能替代容量实测。
