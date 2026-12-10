# Video Agent DS 编码规范

本规范是本仓库的工程契约。它以当前代码、DDL、测试和部署方式为依据，约束新代码以及被修改的旧代码；不是 Python/JavaScript 通用风格指南，也不代替具体业务设计评审。

## 规范用语

- **必须／禁止**：合并和部署门槛。
- **应当／不应**：除非在变更说明中给出证据充分的例外，否则按必须执行。
- **当前实现**：描述本仓库现状，可作为定位入口，不代表所有历史代码都值得复制。
- **现状债务**：当前仍存在但禁止扩散的设计；修改相关区域时必须评估是否一并偿还。

## 证据优先级

1. 用户当前明确要求和根目录 `AGENTS.md`。
2. 当前工作树中的代码、`shared/schema.sql`、`shared/material_schema.sql`、测试与运行配置。
3. 本规范和 `deploy/` 下的专项设计、压测、审计报告。
4. 经验性建议。

若代码和规范冲突，提交说明必须指出冲突究竟是代码缺陷、文档过期还是受控例外，并同时修正应修的一方。不得静默选择更方便的一方。

## 十二部分

1. [架构与职责边界](standards/01-architecture.md)
2. [分布式协议与租约](standards/02-distributed-protocol.md)
3. [数据库与数据访问](standards/03-database.md)
4. [任务、队列与状态机](standards/04-task-queue.md)
5. [外部调用与副作用](standards/05-external-effects.md)
6. [配置、容量与资源预算](standards/06-configuration-capacity.md)
7. [错误模型与用户提示](standards/07-errors.md)
8. [日志、进度与可观测性](standards/08-observability.md)
9. [API、SSE 与前端](standards/09-api-frontend.md)
10. [存储、素材与本地缓存](standards/10-storage-materials.md)
11. [安全与权限](standards/11-security.md)
12. [测试、发布与仓库纪律](standards/12-testing-release.md)

## 服务与组件补充约束

统一规范维护公共规则，目录内 `AGENTS.md` 维护该服务／组件的入口、协议、测试和排障差异。修改多个目录时同时核对相关说明；补充约束不能自行放宽根指令和公共红线。它们面向仓库开发，不自动成为产品模型的运行提示词。

| 目录 | 补充说明 | 范围 |
| --- | --- | --- |
| `api/` | [API](../api/AGENTS.md) | 鉴权、受理、上传、历史、SSE 与控制通道 |
| `dsh-worker/` | [导演](../dsh-worker/AGENTS.md) | turn、Harness 生命周期、工具协议与 checkpoint |
| `edit-worker/` | [生成与剪辑](../edit-worker/AGENTS.md) | 共用媒体入口，按角色区分生成与编辑；沙箱和 provider 回执 |
| `material-indexer/` | [Indexer](../material-indexer/AGENTS.md) | leader、不可变候选发布、索引／引用对账 |
| `model-gateway/` | [模型网关](../model-gateway/AGENTS.md) | 能力范围、模型转发、预算预留与跨修订结算 |
| `shared/` | [共享协议](../shared/AGENTS.md) | 跨服务事务、租约、计数、引用、缓存和配置 |
| `sandbox-runtime/` | [沙箱运行时](../sandbox-runtime/AGENTS.md) | Harness 适配、安全注入、执行与交付契约 |
| `frontend/` | [前端](../frontend/AGENTS.md) | 草稿、分页、SSE 恢复、增量渲染与静态发布 |
| `scripts/` | [脚本](../scripts/AGENTS.md) | 审计、迁移、备份、隔离测试和恢复 |
| `deploy/` | [部署与基础设施](../deploy/AGENTS.md) | service／配置、外部设施边界和发布验收 |

新增服务或改变职责时同步更新本表与对应补充文件，并运行 `tests/check_coding_standards.py` 检查相对链接和代码锚点。生成服务实际复用 `edit-worker/`，不为文档另建空的实现目录。

## 不可绕过的十条红线

1. MySQL 是对话、任务、租约、事件和素材元信息的持久权威；Redis、Milvus、SQLite 和浏览器缓存都不得成为唯一真相。
2. 同类型服务使用完全相同的配置；禁止实例编号、实例专属阈值和按编号分余数。
3. 事务中禁止远程网络调用、模型调用、大文件 I/O、长时间睡眠和无界计算。
4. 未证明幂等或未完成原任务对账时，禁止自动重试可能产生扣费、生成、发布或覆盖的操作。
5. 所有列表、批处理、日志和缓存必须有数量或字节边界；禁止“先全部读入再分页”。
6. 新运行路径禁止跨业务表 JOIN、循环查库、无界 COUNT、深 OFFSET 和按连接周期高频轮询；例外必须给出执行计划、最坏行数和并发预算。
7. 用户业务数据默认软删除；硬删除只允许明确的短期凭证、租约、临时票据、派生缓存和经审批的离线清理。
8. 所有外部调用必须有连接、读取或总墙钟超时；超时不能被心跳或流式空帧无限延长。
9. 错误必须保留机器可判定的 `code/phase/retryable/side_effect_state`；处理中间失败不直接污染用户终态。
10. 每次修改必须验证、提交、推送、部署并验收；不得覆盖或顺带提交用户已有的未提交改动。

## 当前明确债务

- 素材 V2 和导演投影表已采用无业务意义的 `BIGINT AUTO_INCREMENT` 聚簇主键、业务唯一键及审计字段；`accounts`、`conversations`、`turns`、`media_jobs` 等核心旧表仍以业务标识或复合键为主键，尚未全部达到最终建表规范。新表禁止继续复制旧模式。
- 运行路径只保留对单条 `conversations.workspace` 的两处 `JSON_TABLE` 展开；若单对话工作区未来允许十万级文件，必须迁移为独立分页投影，不能只提高页大小。
- 部分旧接口仍支持页码/offset 兼容形状；高基数新列表必须优先使用稳定游标。
- 沙箱 SDK、Milvus 等外部系统可能出现迟到返回。任何修复都必须保留 attempt/execution 身份隔离，不能只依靠“当前租约还在”。
- `deploy/DB_STANDARDIZATION_AUDIT.md` 保留首轮发现；后续状态以 `deploy/DB_RISK_REMEDIATION.md`、本轮逐条 SQL 清单和实际发布验收为准。不可变 collection 的构建成本、单主机维护锁边界及外部程序占用磁盘的限制仍需遵守，不能把规范当作容量证明。

## 当前数据库与恢复契约

- 用户确认：允许停服，不要求旧运行协议兼容；现有数据必须保留。停写后迁移最终结构，不增加长期双写／双读兼容分支。
- `queue_admission_usage` 由 6 个数据库触发器随权威任务事务更新；原始状态和计数必须一起提交或回滚。对账发现漂移后 fail closed，禁止在线清零蒙混通过。
- `sandbox_allocation_attempts` 的 allocation token 必须在远程创建前提交；迟到回执、查询和清理都绑定原 attempt。未知原分配保留容量直到确认清理或期限结束。
- 物理 collection 发布后不可修改；新变更使用唯一候选，通过完整校验和 SQL lease CAS 后发布。alias 不能作为业务权威。
- 维护必须同时停止全部写服务、取得本机文件排他锁与数据库 advisory lock，并核验其他 SQL 客户端。跨主机／绕过 shared.db 的写者必须另外停止。
- 备份与恢复包含时间字段、JSON、二进制、原列名和触发器；只能排除真正的 STORED/VIRTUAL GENERATED 列，不能漏掉 DEFAULT_GENERATED 时间列。恢复演练只写空隔离库。

## 变更时如何使用

- 先按改动主题阅读对应分章中的“当前实现锚点”和“强制规则”。
- 在设计或 PR 描述中写出：权威数据、幂等键、状态转换、超时、重试、最坏数据量、并发数、失败恢复和用户可见结果。
- 使用 [Code Review 清单](checklists/code-review.md)。涉及 SQL 使用 [数据库变更清单](checklists/database-change.md)，涉及发布使用 [部署清单](checklists/deployment.md)。
- 若引入新协议或状态，必须先写不变量和故障场景测试，再写正常路径。
