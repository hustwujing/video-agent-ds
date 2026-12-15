# V6 非付费回归夹具与过程补证

本轮仅操作隔离 MySQL `127.0.0.1:13307` 的随机自有库、临时 Redis、loopback HTTP 对象夹具，以及已核实为测试设施的本地 Milvus。没有生产写入、云模型或付费供应商调用。以下修改只改变测试设施与证据，不改变在线 SQL、配置、调度或容量预算；不以它们替代十万到达或云端验收。

## 分页夹具

`tests/run_pagination_check.py` 在 API 启动前运行随机端口、64 MiB、无持久化的自有 Redis。就绪总期限 5 秒；PING 后核对 `INFO server.process_id` 等于原 Popen PID，显式使用非 Cluster 模式。API 所有后台线程结束后才回收 Redis；正常 TERM 最多等 5 秒，必要时 kill 并等待回收。端口归属不符、提前退出或就绪超时均失败，不能连接他人的实例继续测试。

`tests/check_pagination.py` 用 ContextVar 将未提交夹具 cursor 传给 TestClient 请求上下文；独立 Refresher 线程仍使用原 `db.tx` 和该随机测试库的独立连接，避免把同一 PyMySQL cursor 同时交给请求与后台线程。原分页、游标稳定性、删除/插入、权限、完整遍历断言均保留。最后以准确账号、会话、turn 和素材键查询确认事务回滚，检查没有 provider attempt。

实际 GET 调用按单页或完整有界分页操作接入 `DirectToolEvidence`，31 次调用产生 62 条工具事件。负向请求前绑定准确注入点；原 HTTP 结束事件、响应 request/trace ID 和实际断言一致。以下五条各恰一次，不豁免同套件其他错误：

| 注入点 | HTTP 状态 |
| --- | --- |
| `page_size_over_limit` | 422 |
| `invalid_conversation_cursor` | 422 |
| `invalid_workspace_cursor` | 422 |
| `absent_conversation_files` | 404 |
| `absent_conversation_runs` | 404 |

策略为 `tests/v6_pagination_policy.py::EXPECTED_ERRORS['all_cursor_sql_collections']`：`pagination_rejected/pagination`，逐注入点 min/max=1，核对实际 status。原关闭 Redis 导致的 `priority.refresh_failed` 不在豁免范围；修复后实测为零。新增回滚/副作用断言曾误用 provider_attempts 不存在的 id 列，首次诊断失败保留，改为原 request_key 后复测通过。

## 本地 Milvus

`tests/v6_milvus_hooks.py` 包装原 `test_two_indexers_and_real_milvus_candidate_publish` 的真实 SQL 领取和 SDK 调用，不替换供应商响应。逐调用证据包括两 Indexer 的原租约竞争、建集合、写入、flush、计数、准确文档读取、切别名及删除。最后按准确随机 collection/alias 验证不存在，不枚举或触碰其他对象；SQL 复查原 lease 已释放。

SDK 多行错误在作用域内转为单行 JSON；保留完整有界 `sdk_record`、原记录 SHA256 和原 call ID。单条最多 16 KiB，错误最多 16 条，超限失败；不按异常类吞错。只有真实 MilvusException code=1600、错误中的 alias 与本次准确 alias 一致、且处在指定调用注入点时，才分类为 `milvus_alias_absent/milvus_lookup`。其他 SDK 错误仍失败，正常日志保留原级别。

策略为 `tests/v6_milvus_hooks.py::EXPECTED_ERRORS['test_two_indexers_and_real_milvus_candidate_publish']`：准确两条错误，分别为首次创建前查询和删除后复查；min/max=2、result_count=0、matched_count=1。实际验证原文、数量、调用顺序、唯一写入/切换及最终无残留；22 条工具事件。范围是自有组件调用与本进程 SDK 回执，未声称采集 Milvus 服务端日志或完成真实导演模型链路。

## 证据与限制

私有报告位于 `.data/source-migration/v6-nonpaid-coverage/`，不提交日志或数据库内容。保留每次失败与修复关联，不修改旧报告、不手工改 gate：

- 原优先级 19 项、external reconciliation 20 项在正确夹具下完整复测，均业务通过，旧 hook 缺失仍为 `needs_review`。
- 分页最终报告 `search-diagnostic-run_pagination_check-zzz-pagination-hooks-fixed-process.json`，实际五个预期 HTTP 错误完整采集，过程通过。
- Milvus 报告以最终 `search-diagnostic-run_real_machine_expansion-zzzz-sdk-final-process.json` 为准；早期原文与清理证明全部保留。
- `search-coverage-final.json` 逐项关联初轮、诊断、复测与报告 SHA256；业务通过不自动代表其他旧用例已完成过程验收。

公共 manifest 的策略映射由集成人统一登记；本轮未自行修改公共 manifest，未提交或部署。
