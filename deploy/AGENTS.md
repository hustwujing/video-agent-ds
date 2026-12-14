# 部署与基础设施开发约束

本文件适用于 `deploy/` 的 service、配置示例和专项部署说明。先读[根约束](../AGENTS.md)与[统一规范](../docs/CODING_STANDARDS.md)，执行[部署清单](../docs/checklists/deployment.md)，参考[测试发布](../docs/standards/12-testing-release.md)及[服务配置](SERVICE_CONFIGURATION.md)。

## 服务与配置边界

- API、导演、统一媒体 Worker、Indexer、网关的启动脚本是服务入口；媒体四类任务复用 edit-worker，内部队列、执行和续办池独立。Nginx、Redis、对象存储和测试 Milvus 等基础设施按实际部署区分本机／托管职责。
- 同类型服务使用同一份配置与代码，按集群预算除部署数向下取整；应用不读取 systemd 实例编号，运行文件使用短期 PID／随机 token，角色日志用文件锁共享轮转。
- 数值配置以 [runtime_config.py](../shared/runtime_config.py) 为准；示例不得含真实密码、token、Cookie、签名 URL 或用户数据。正式配置只留 `.data/`。
- 不擅自修改托管 Redis/Milvus/存储的部署或全局参数；先核对当前配置和服务归属。运行应用账号与数据库迁移管理账号分离。

## 发布约束

- 先验证、显式暂存、提交并推送 GitHub，再将确切 commit 同步到部署目录；不得覆盖用户未提交修改、`.data/.venv/.w` 或对象原件。
- 涉及数据库协议，先查任务、有效租约、provider 在途和 sandbox cleanup，再停全部写者、维护锁、备份、迁移、校验及恢复演练；详见[统一整改记录](DB_RISK_REMEDIATION.md)。
- 有索引协议变更时先启动 Indexer、等待新候选就绪，再恢复业务服务；其他变更按实际依赖决定服务顺序。
- 产品静态资源必须发布到新不可变目录并切 ingress root、渲染、`nginx -t`、reload。不能把首页挂回 API 生命周期。
- 纯开发文档同步只核对文件与服务健康，不要求停服、数据库迁移、服务重启或重新发布未变化的前端资源。

## 验收与排障

- 核对远端 commit、部署文件 hash、服务实际 PID／配置、健康与目标业务结果；不能仅凭 systemctl active 宣称完成。
- 数据库验证按 schema/索引/触发器、行数／摘要及只读对账分层进行；原故障任务必须确认终态、事件和产物。
- 配置、旧代码、不可变前端与数据库备份保留私有回退位置；DDL 不能靠 Git 回退假装撤销。
- 文档和配置链接使用[规范检查](../tests/check_coding_standards.py)，Nginx 变更必须检查实际生成配置。失败如实记录并执行已验证恢复路径。
