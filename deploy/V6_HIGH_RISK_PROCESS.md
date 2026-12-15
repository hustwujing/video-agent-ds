# V6 三项高风险过程验收

本次只补三个既有 selector 的实际调用观测与断言，未修改公共 runner、collector、manifest 或 ProviderDeletion 的共享 setUp/fixture。原业务断言继续执行；不能用 suite 退出成功替代过程判定。公共门禁仍拒绝缺少身份、工具回执、错误原因、数据或执行断言的报告。

| 稳定 ID | 实际路径与身份 | 精确预期故障 |
| --- | --- | --- |
| RM-PROVIDER-DELETION-006 | 隔离 MySQL，两个原 job/request_key/task；真实删除与迟到回执由两线程 Barrier 同步竞争，ContextVar 在各线程独立继承；完成/归档状态及原费用不被回写；提交入口 spy 观测为 0 | 两次归档原 job 的无任务身份 terminal 写被 LeaseLost 拒绝；ownership，result_count=0 |
| RM-SANDBOX-RECONCILIATION-006 | 隔离 MySQL；两次实际 create_sandbox 入口共享原 allocation row/token/attempt；原底层 create 的受控丢回执注入只调用一次；第二次不调用供应商 | 原 create TimeoutError 一次，原 pending OperationError 一次；sandbox_allocation，submit_count=1、result_count=0 |
| RM-DIRECTOR-RELAY-004 | 已安装 native SDK、真实 relay/TCP 和隔离账本；loopback 上游接收一次 POST 后断连，HTTP request ID 与账本 request_id/input_id 一致；未知结果不重发 | 同一原请求的 stream_error、model_result、http.end 与实际 native 返回合计四个信号；model_request；两条 HTTP 日志准确 request_sent=true、response_bytes=0 |

策略由 [high_risk_process_hooks.py](../tests/high_risk_process_hooks.py) 的 POLICIES 单独维护，按 code、phase、注入点、精确次数及逐事件有界数据匹配。实际日志逐条保留 SHA/来源行与原因；不把 unknown 变成成功模型结果。native 工具 wrapper 的 completed 只表示本地调用返回，result_category 为 native_original_request_unknown，同时仍带原 Failure 并接受错误门禁审查。父线程未给任意上游身份背书：测试只在真实 relay handler 入口标注本用例实际注入点，原 session/input/lease 仍由运行实现验证。

本地验证使用独占随机隔离 MySQL 库及随机 loopback TCP；无真实模型、沙箱云创建或生产业务写。三个独立 run_unit 的业务与过程均通过：错误信号分别 2/2/4，工具 start/end 事件分别 16/4/2，全部 capture 完整。私有清单及规范化原证据在 `.data/source-migration/v6-high-risk-process/final/`；初轮报告同根目录 first/ 保留。每个 suite 仅运行准确 Class.selector，防止把其他未接 hook 的用例当作已覆盖。

本次测试改动不改变运行 SQL、配置、DDL、生产调用或容量；不构成新的云可用性或十万并发认证。主线程另负责 model_trace 原 HTTP 诊断字段及其 loopback 回归，见 [导演传输诊断](V6_DIRECTOR_TRANSPORT_DIAGNOSTICS.md)。发布与公共 manifest 的策略整合由主线程统一完成。

删除用例新增读取 request_key 的核验查询使用 `WHERE job_id=%s LIMIT 2`，第二行作为意外重复的哨兵并继续断言不存在。实际隔离 MySQL EXPLAIN 使用 `uk_provider_request`、ref 访问、估计一行；结果上界两行，不新增运行查询。收紧边界后仅重跑对应 selector，业务及过程仍通过，准确报告在 `provider-bounded/`；计划为 `provider-query-explain.json`。`fixture-preservation.json` 逐函数哈希确认共享 setUp/fixture/close_database/drain 与 HEAD 完全一致。Python 编译、diff whitespace 与规范链接/锚点检查通过。
