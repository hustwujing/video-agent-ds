# 运维与迁移脚本开发约束

本文件适用于 `scripts/`。先读[根约束](../AGENTS.md)与[统一规范](../docs/CODING_STANDARDS.md)，按内容使用[数据库清单](../docs/checklists/database-change.md)和[部署清单](../docs/checklists/deployment.md)。

## 职责与边界

- 脚本用于迁移、审计、导入、发布和服务编排，不成为 API/Worker 在线业务协议的第二实现。
- 修改前确认脚本是只读报告、dry-run 还是实际写入；命令帮助和输出必须明确范围、前提及失败状态。
- 测试夹具只能创建／删除自己拥有的隔离库、记录和外部测试资源。数据库名、路径和对象身份都要校验。

## 迁移与数据保护

- 用户允许停服、不要求旧运行协议兼容，但业务数据必须保留。迁移使用 [maintenance.offline](../shared/maintenance.py)，先停止全部写者、核对外部在途和其他 SQL 客户端，再备份。
- DDL 前检查管理权限及 binlog 对触发器的要求；不为迁移放宽数据库全局安全设置，不给运行服务提升到管理账号。
- 备份包含全部原始业务列、时间、JSON、二进制及触发器；核对 SHA、行数与业务摘要，并在空隔离库恢复演练。
- DDL 的隐式提交不可由 DML rollback 撤销。失败保留源、归档及备份，保持明确停服状态；不能删源后冒险恢复。
- 重复执行验证完整状态，不以“某表非空”判断完成；回填提交前复核版本／workspace，不覆盖新业务状态。
- [存储盘点](storage_inventory.py) 始终 report_only，不自动删除对象；[投影审计](audit_db_projections.py) 不修复、不重放任务。

## 验证与排障

- 文档链接／代码锚点使用[规范检查](../tests/check_coding_standards.py)；数值配置变更同步 [生成器](render_config_reference.py)、示例与[配置参考](../deploy/CONFIGURATION.md)。
- 数据库迁移使用[专项隔离回归](../tests/check_remaining_db_risks.py)验证失败、重复执行和恢复。输出含用户 ID、配置或数据时只留私有 `.data/`。
- 记录 commit、前后 schema/摘要、备份位置、实际服务状态与恢复步骤；异常退出不能误报发布成功。
