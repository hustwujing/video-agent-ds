# V6 研究选择 SQL 访问边界

本次复核在隔离 MySQL 8.0.46 中执行，不连接生产、不执行模型或沙箱云任务。旧查询的真实计划与扫描记录保留在私有 `v6-final-sql-research/actual-plans-before-fix.json`；最终逐调用计划、补充规模计划及外层过程验收分别保存在同目录 `actual-plans.json`、`supplement-plans-fixed.log`、`bounds-process-gate.json`。

## 已修复的历史扫描

| 操作 | 原路径实际证据 | 最终路径与实测边界 |
| --- | --- | --- |
| 参考解析完成 | 10,000 条同会话历史加当前候选，原 UPDATE 的 JSON EXPLAIN 估算扫描 9,946 行；等价 WHERE 的只读 EXPLAIN ANALYZE 实际读取 10,001 行、命中 1 行 | 从已锁定原任务 payload 取唯一 ref_id，保留 conversation_id、analysis_job_id、is_deleted 围栏，`uk_reference_candidate` 精确定位；实际读取 1 行 |
| 排队参考解析取消 | 原 cid+analysis_job_id 谓词同样没有准确访问路径 | 复用已读原任务 ref_id，唯一键更新并保留原 job 围栏；附件解析没有候选则不更新，无新增查库 |
| 64 个引用的批量匹配 | 128 组 × 12 个待选候选，加 10,000 条同 token 的已不可用历史，原优化器选择 group 索引的 cid 前缀，实际读 11,536 行 | `FORCE INDEX(idx_research_candidate_token)` 固定 token/usable/is_deleted 范围；实际最多读取 1,536 条有效候选，历史未进入在线匹配 |
| 两张研究表的软删除分页 | 原优化器选择 pending/group 前缀，分别实际读取 10,128/11,536 行再排序截取 5,000 行 | 只为这两张新表选择既有准确 page 索引，最大配置 5,000 时实际各读取 5,000 行；其他表保留原分页索引与白名单 |

| 通用软删除及素材引用批次 | 10,000 行表取 5,000 个稠密或稀疏 PK，旧 IN 和仅 min/max 形状仍可能选择 PRIMARY 全索引扫描；等价只读计划实际读 10,000 行 | 通用更新与两类素材引用的加锁读取/更新均使用 `FORCE INDEX(PRIMARY)`、min/max 范围及原 IN 精确过滤；普通 assets、研究表与两类引用表稠密/稀疏实测最多读 5,000 行 |

EXPLAIN JSON 的 `rows_examined_per_scan` 是优化器估算；上述实际读行数来自 SELECT 的 `EXPLAIN ANALYZE`。UPDATE 未执行 EXPLAIN ANALYZE，更新行为由真实终态/取消事务测试覆盖，不把等价 SELECT 的耗时称为 UPDATE 耗时。删除更新及素材引用读取/更新的最终计划为 PRIMARY range。最初全扫描证据没有删除：`deletion-range-plans.json` 保留三种分布的原形状/仅范围/最终形状对照，`material-range-plans.json` 保留两类引用表和 assets 的稠密/稀疏 20 份对照；实际源调用计划见 `deletion-final-plans.json`。

## 原身份和事务

提交仅允许准确 ref_id 或 asset_id 二选一。候选绑定由原会话锁和唯一候选锁保护，一次任务只绑定一个 ref_id；恢复继续读取原 media_jobs.payload，不重新从名称或当前结果选择候选。完成与排队取消继续沿用会话→原媒体任务锁序，不增加数据库往返、不新增索引或远程 I/O。

若调用者改写内存 job.payload，完成仍使用 SQL 当前原任务 payload。候选已归属于新的 analysis_job_id 时，旧任务回执不能更新它；附件解析不更新任何候选。取消终态通知保留原 job_id 和 cancelled 状态，不创建新的媒体任务或选择授权。历史行、原查询结果和原素材均保留；变更没有付费授权转换。

研究选择仍由原会话锁串行化：最多 128 个 pending 组，每组最多 12 个候选；卡片每次最多 12 个选项；方案最多 64 个引用。确认、刷新替换、选择事实、卡片回执和续接消息在同一事务提交或回滚。只调整访问路径，不改变上述协议或增加逐项查库。

删除批次仍使用原白名单表/列，不从用户输入拼标识。min/max 不依赖 ID 输入顺序，IN 保留原页面精确集合，空批不执行引用 SQL，游标推进到 max(ids)。素材引用继续先按主键锁 ref，再调用既有素材计数协议；归档、计数和游标在同一事务回滚，重复归档不重复扣减。计数 helper 未改：其既有 executemany UPDATE 最坏会执行 5,000 个计数更新，不能把整个清理事务称为固定次数 SQL；本轮消除的是引用和通用表对全部历史的扫描，没有绕开原计数锁序。

## 测试及适用范围

`tests/test_v6_research_sql_bounds.py` 的 `ResearchSQLBounds` 八项测试覆盖上述规模、原 payload、候选重绑、附件解析、取消和原终态通知，以及普通表无序 ID/空页、5,000 个稀疏引用的计数/回滚/重放/外会话空洞保持。每项接入实际工具过程 hook；外层 `scripts.run_real_machine_cases.run_unit` 重新采集 stdout 并独立核验，8/8 业务及过程通过，`release_ready=true`，36 条真实工具事件、无预期错误例外。8 项原 provider/deletion 测试与这 8 项联合 16/16 通过，日志 `deletion-final-tests.log`。首次扩展夹具的 EXPLAIN JSON 读取误把嵌套 table 当顶层，测试失败记录在 `material-failure.log`；修正测试遍历后重跑通过，未放宽访问上界。策略为 `schema_version=1`、`agent_required=false`、`log_phases=[execution]`、`expected_errors=[]`。它们是隔离 SQL 和工具验收，不证明自主 Agent、云模型或十万用户并发；容量验收见 [V6 容量报告](V6_CAPACITY.md)。

复现需使用隔离 MySQL 的 mysql.env，并显式设置 `XIAOBAI_DB_HOST=127.0.0.1`、`XIAOBAI_DB_PORT=13307`、独立 `XIAOBAI_DATA`、`TMPDIR`、`XIAOBAI_REDIS_URL=''`、`PYTHONPATH=.:tests:dsh-worker`，再运行 `.venv/bin/python tests/test_v6_research_sql_bounds.py -v`。夹具仅创建并销毁 `xiaobai_claim_check_*` 数据库，禁止改为生产连接。

最终 SQL 审查同时包含原研究迁移的停写例外：全量完整性检查、历史准确 token 归属读取、pending 聚合与有界逐卡离线转换不属于在线请求路径。它们必须在维护屏障内、原备份和最终精确目标行验证保护下运行，不能将返回 LIMIT 当作物理扫描上界；故障保持协议非 ready 并保留原备份。上线仍由总发布流程执行停写、备份、最终结构/协议验证，不单独运行本测试触发迁移。

逐调用 SQL 复核最终为 92 项：72 项有准确当前语句的实际 MySQL 计划，20 项 INSERT VALUES/DDL/事务控制明确不适用，未以代表性计划替代未测语句。同函数原 cancel 四语句、素材释放三语句和通用更新均已重新审查。当前 schema/source/function/dependency 摘要绑定于私有 `FINAL_SQL_REVIEW.v6_research.json`，不可在源变化后直接复用。此处不包含 frontend 独立审查的离线 ExactChanges/SQLite helper。
