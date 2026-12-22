# V6 沙箱新提交交付清单契约

Codex 真机剪辑已产生成片，但主导演第一次 `run_sandbox_task` 省略 `expected_artifacts`，收到 `invalid_input` 后才修正。原错误与旧过程报告保留；后续成功不改写首次结果。本改动解决模型工具声明与既有文件交付验证不一致的问题，不把原真机过程追认为通过。

## 最终协议

每次新的 `run_sandbox_task` 必须显式提供 `expected_artifacts`：正文 `result_mode=text` 传 `[]`，文件 `result_mode=files` 传非空最终文件名清单。现有服务端文件名校验继续限制最多 32 项、每项 1–120 字符、无路径／空白／控制字符／点开头以及不区分大小写的重复名称。工具字段说明、工具总说明、导演提示、runtime POLICY 和 checkpoint 恢复提示同时声明该协议。

模型接收的 schema 由 `SCHEMAS` 经共享 Harness 的 tools.json／native lifecycle parameters 与 MCP tools/list 原样发布；没有添加条件 JSON Schema 分支。现有 `validate` 在进入 `Tools._call` 前拒绝缺字段，files 空数组与 text 非空数组继续由既有 `shared.task_contract`／`shared.media` 的校验在任务写入前拒绝。schema 的 `maxItems` 提示不替代现有服务端数量校验。

`update_sandbox_task` 的 required 字段和部分修改合并逻辑不变；省略清单仍继承原交付要求。没有转换历史 payload、修改原任务身份、重提失败／unknown 任务、改变租约／取消／配额／重试协议。所有 SQL、事务及外部调用函数的源码保持逐字相同。每次入口只增加固定 schema 必填字段检查，无额外 SQL、远程调用或无界资源；不据此声称完成新一轮十万用户压测。

## 定向验证与证据边界

`tests/check_sandbox_submission_contract.py` 的 `SandboxSubmissionContract.test_explicit_delivery_contract_rejects_before_submission_and_preserves_updates` 在随机自有 MySQL 数据库、自有 Redis 夹具中执行真实 Tools→media 提交；不启动 Worker、模型、供应商或云沙箱。覆盖 text/files 缺字段且事务未进入、files 空清单、text 非空清单均无任务写入，两个合法任务持久化、部分 update 继承原清单，以及原任务精确取消与无 allocation/provider attempt。缺字段验证用阻断 spy 证明 `db.tx` 为零次；持久化成功和最终零外部资源由实际 SQL 读取断言。

同文件 `POLICY` 为可 `ast.literal_eval` 解析的纯字面量。四次预声明 `invalid_input` 错误必须精确命中次数和 `failed_attempt=1/retry_limit=2`。phase／injection_point 来自隔离夹具中的准确失败调用作用域，不冒充产品日志已有该分类。独立 runner 从子进程原输出重新采集全部 22 条工具事件、4 条明确预期错误；三个工具路径／无重复／原身份断言均实际查询本夹具数据，不使用固定成功结论。

私有证据目录：`.data/source-migration/v6-sandbox-submission-contract/`：

- `process-final/report.json`：业务与独立过程 gate 均 passed，4 条预期错误、22 条工具事件，无缺失理由。首次 `process/report.json` 保留 needs_review：测试包装操作名与真实 correction 事件不同；只把包装名修为实际工具名后重新采集，没有过滤事件或放宽 collector。
- `unit.log`：`test_sandbox_recovery`、`test_task_contract` 共 29 项通过。
- `affected.log`：两项 AgentOnlySandbox 原断言通过；同次错误的 Inbox 类名保留。`inbox-final.log` 精确正确类名复测通过，使用本地 HTTP 模型替身；原 SDK ResourceWarning 保留，不把此旧 suite 声称为新过程 gate。
- `task-sql-final.log`：原 `check_task_contract.main()` 在随机自有数据库完整通过。首次 `task-sql.log` 因测试环境打开素材同步而无库素材失败，修正独立夹具 `XIAOBAI_LIBRARY_SYNC_ENABLED=0` 后复测；未改变产品断言。该旧脚本无完整新过程 hook，不冒充过程验收通过。

复现新 case（必须使用创建随机库的此测试类，不直接向现有库执行测试 SQL）：

```bash
PYTHONPATH=.:tests:dsh-worker:edit-worker .venv/bin/python -m unittest \
  check_sandbox_submission_contract.SandboxSubmissionContract.test_explicit_delivery_contract_rejects_before_submission_and_preserves_updates -v
```

按部署环境私下加载数据库凭证，设置数据盘 `TMPDIR`、测试 `XIAOBAI_DATA`；不得打印凭证。独立 runner 使用上述唯一 selector、同文件 POLICY 和专属私有 manifest；正式 manifest 由发布负责人注册。

## SQL 与发布

[精确 SQL 上下文复审](db-audit/V6_SANDBOX_SUBMISSION_SQL_CONTEXT.json) 绑定 `dsh-worker/tools.py` 的 14 条原 SQL：key、query、parameters、完整函数源码及依赖 hash 均未改变，所有其他 AST 节点不变，原执行计划继续有效。仅更新这 14 行的文件 hash／行号和复审依据；其余 1171 行保持原样，没有声称新执行 EXPLAIN。`tests/check_final_sql_review.py` 校验完整 1185 条审查。

发布负责人统一提交、推送、同步宿主文件；安全检查在途任务后，按现有流程更新三个配置一致的 DSH 实例，使常驻 Harness 与恢复提示重新加载新工具声明。该契约改动本身不需要 DB 迁移、历史数据重写或云沙箱模板发布；本批其他沙箱提示改动由其专项发布说明管理。上线验收仍需后续授权的新真机调用验证，不能重放原失败任务。当前未执行生产写入、付费调用或部署。

## 新建任务完整字段说明

一次剪辑的首个提交漏填 title，入口在外部调用前拒绝，模型更正后交付成片，原过程仍不通过。此前 schema 已包含五个必填字段，提示仅强调交付清单和模式。现在工具声明和总说明、导演运行策略、逐轮恢复与追加提示、素材上下文共用同一份新建字段清单。title 给出简短任务标题，instruction 给出处理目标和验收标准，input_mode、result_mode 和 expected_artifacts 保留原有规则。更新任务仍只要求 job_id 与 instruction。

check_sandbox_submission_contract 在隔离 MySQL 与 Redis 下核验四处说明和工具声明，逐个省略必填字段并断言具体错误。保留原过程采证、失败注入次数和零外部提交检查。线上用独立 RM-VIDEO-EDIT-002 检查真实路径和成片。已发生的缺参失败不得回填为通过。

只更新导演工具说明与输入提示，沙箱任务载荷、Agent 执行及回执校验不变。只增加固定长度提示，现有输入预算、确认、租约、重试次数和准入保持不变，不新增 SQL、队列或外部请求。发布前核对任务和清理，备份环境与文件，确认数据库兼容及 Nginx 检查通过。重启全部 DSH Worker，核对系统策略、配置一致、工具清单与健康状态。回滚须将共享声明与使用方一同恢复，不重放历史任务。
