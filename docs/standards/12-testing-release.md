# 12. 测试、发布与仓库纪律

## 测试层次

| 层次 | 当前形式 | 适用内容 |
| --- | --- | --- |
| 纯单元 | `tests/test_*.py` | 状态分类、容量公式、协议校验、前端后端小组件 |
| 真实 SQL | `tests/check_*.py` + 隔离 MySQL/回滚事务 | 锁、领取、幂等、分页、索引、投影、权限 |
| 浏览器逻辑 | `tests/check_*.cjs` | 等待、分页、SSE、前后台刷新、增量渲染 |
| 故障注入 | mock 外部 + 真实 SQL/文件锁 | 迟到回执、租约丢失、磁盘/网络/进程错误 |
| 容量基准 | benchmark 与专项报告 | 10 万队列/素材、并发领取、内存/SQL/磁盘边界 |
| 线上验收 | curl、状态、日志、目标任务 | 实际配置、服务健康、用户结果和资源清理 |

新协议先写不变量和故障测试，再补正常路径。测试不能只断言“返回 200”。

## 真机 Case 集合与回归选择

- `tests/real_machine_cases.json` 是真机 Case 的版本化 manifest；当前固定 122 条，区分原有 61 条和新增 61 条。每条必须有唯一 ID、suite、selector、影响标签和用户／权威／投影或外部状态／日志断言。真实付费调用必须声明 `requires_env`，未授权时只记 skipped，不能冒充 passed。
- `scripts/build_real_machine_manifest.py` 生成并校验数量与唯一性；`scripts/run_real_machine_cases.py` 执行 suite 并输出逐 Case JSON 结果。不得手工把失败项改成通过。
- 正常复杂链路、分布式竞争、SSE、素材版本、BOSS、容量、依赖异常、浏览器 UX 与错误素材提示必须同时覆盖；故障/压力 Case 不能替代正常业务 Case。
- Case 失败后先修复并回归原失败 selector，再按 `impacts` 判断已通过 Case。受影响的 suite 必须回归，无共享代码、schema、配置、协议或用户界面的 suite 可以不跑，但报告必须写明判断依据。
- 程序性错误必须清零。非程序性错误若表现为用户不知道哪里错、怎么改、是否已受理、是否可重试，视为发布阻断；错误提示至少包含发生了什么、定位和可执行指导。
- 真机并不等于访问生产：隔离 MySQL、真实 Chromium、本机进程/TCP/信号、loopback HTTP/S3 和测试 Milvus 均属于真机；不得调用付费模型、生产 BOSS 或破坏托管集群。

## 最低验证要求

- Python：受影响单测、`py_compile`，必要时完整 `unittest discover`。
- JavaScript：`node --check` 和对应 `.cjs` 测试。
- 真机集合：manifest 数量／唯一性门，受影响 Case 报告；发布前执行全部非付费 Case，并对已授权付费 Case保留脱敏结果和上游任务号。
- SQL：真实 MySQL 8，覆盖独立连接竞争、rollback、唯一键、索引/EXPLAIN；测试库名必须为受控 disposable 前缀。
- 配置：`python -m shared.runtime_config --check`，生成文档与代码选项集合一致。
- 前端：不可变发布目录、资源 200、CSP/Cache-Control、前后台恢复和预览。
- Nginx：渲染后 `nginx -t`，再 reload。
- 部署：systemd active、实际 PID/配置值、数据库迁移列/索引、目标任务端到端结果和清理。

## 并发与分布式测试

- 使用多个真实数据库连接和 barrier 制造竞争，不用单连接顺序调用冒充并发。
- 测试同一任务、同一账号不同任务、不同账号和不同服务实例。
- 注入进程退出、租约刚过期、续租与完成并发、旧回执迟到、取消与结果同时到达。
- 检查权威表、投影、事件、计数、引用和外部调用次数。
- 对可能重复扣费/生成的路径，必须断言最多一次提交或只查询原 ID。

## 数据库测试安全

- 默认只读；写测试使用事务回滚或自己创建并最终删除的隔离数据库/记录。
- 禁止在业务库跑破坏性 DDL、全量修复或 `EXPLAIN ANALYZE` 锁定调度语句。
- 迁移演练先完整备份和 restore 到空库；失败保留证据。
- 测试数据不能进入 Git 审计文件；只提交脱敏统计、执行计划和生成器。

## 提交纪律

- 开始前看 `git status`；现有修改属于用户，禁止 reset、checkout、覆盖或顺带格式化。
- 只显式暂存本任务文件。提交前检查 cached diff 和 `git diff --check`。
- 一个提交包含一个可部署的完整行为：代码、测试、配置说明、迁移和用户文案同步。
- 不提交 `.data/`、`.w/`、虚拟环境、正式配置、日志、凭证、用户数据和生成产物。
- commit message 描述行为，不写“update/fix stuff”。
- 每次完成必须 push GitHub，并核对远端 commit；网络失败不能宣称已推送。

## 部署前

1. 明确受影响服务、数据库和前端。
2. 查询 queued/running、有效租约、上游在途和 cleanup；决定等待、恢复还是停服。
3. 备份正式配置、当前代码和数据库；DDL/迁移使用 `shared.maintenance.offline()`。
4. 验证迁移可重入、数据校验和回退条件。
5. 前端修改先发布新不可变目录，不覆盖当前目录。
6. Nginx 配置先 render 和 `nginx -t`。

## 部署顺序

- 有 DB 协议变更：停所有写者 → 获取维护锁 → 备份 → 迁移/验证 → 启动权威依赖/Indexer → 等 readiness → 启动 API/Worker。
- 无 DB 变更：只重启实际受影响服务，但线上目录仍同步到同一提交。
- 同类型服务全部使用相同代码和配置；不做某一实例的永久特例。
- 前端切 root 后 reload Nginx；API 重启不应影响首页静态资源。
- 不在部署中删除旧前端目录、数据库归档和上个可回退代码。

## 部署后

- 核对远端 Git commit、线上关键文件 hash 和服务 PID/启动时间。
- 检查实际运行配置而不只看 example。
- 验证健康、鉴权、提交、状态、取消、SSE、下载和本次变更的目标 case。
- 观察 MySQL 连接/锁、队列最老等待、错误率、Worker retry/cleanup、Indexer lag。
- 若修复卡住任务，必须确认最终任务状态、产物、事件、旧/新外部资源都已清理。
- 失败时按已验证回退步骤恢复，不做临时线上手改后遗忘代码。

## 文档维护

- 新配置同步 `runtime_config`、生成器、example、CONFIGURATION 和专项设计。
- 新状态/事件同步后端、前端文案、可观测性表和测试。
- 新表/索引/迁移同步 schema、数据库规范、审计和部署步骤。
- 新风险若暂不解决，进入“当前债务/残余风险”，不得从报告中省略。

具体执行使用 [部署检查清单](../checklists/deployment.md)。
