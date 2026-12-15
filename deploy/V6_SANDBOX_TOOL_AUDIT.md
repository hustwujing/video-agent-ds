# V6 沙箱逐调用过程证据

三种 Harness 的任务活动卡仍是最近3项聚合；它不再承担完整工具路径证明。新增独立 Journal 工具事件，逐条记录真实工具调用身份、工具名、明确结果及实际退出码。没有记录代码、命令参数、工具输出正文或模型推理。宿主将有界记录沿现有事件游标提交，并在事务成功后输出 telemetry；不新增供应商请求、不为补日志重新运行旧执行。

## 协议与实际调用点

- DeepSeek 的 `code_tool.main` 将原 MCP request.id 传给实际 execute；参数校验通过、调用受控脚本前发 start，返回实际 exit_code 后发 end。脚本退出0=completed，非0/124=failed；没有取得退出码（例如启动/收集异常）为unknown。非法参数没有执行脚本，不伪造 execute 成功记录，原 issue 诊断保留。
- Claude 从 stream content_block_start/assistant tool_use 的真实 ID 开始，从对应 tool_result 结束。is_error=true 为failed、显式false为completed、缺少此证据为unknown；不把 finished 视作成功。重复 stream/assistant 声明不会增加第二次实际调用。
- Codex 从 item.started/item.completed 的真实 ID 记录 command_execution、file_change、mcp_tool_call。命令以实际 exit_code 为准；非命令须明确 completed/failed 状态或 error，缺结果为unknown。没有对应结束的调用保持 open。

操作白名单：execute_python、execute_bash、Bash、Read、Write、Edit、Glob、Grep、command_execution、file_change、mcp_tool_call。新增 native 工具须整体评审映射，未知操作不补造为execute。

Journal 的 kind 为 tool.start/tool.end，宿主 telemetry event 同名；字段包含 call_id、operation、outcome，实际存在才有 exit_code。native_call_id 保留原 MCP/native ID。call_id 明确加原 execution 命名空间：DeepSeek 为 `<execution>:<MCP进程sessionUUID>.<requestID>`；Claude/Codex 为 `<execution>:<harness>:<本执行内调用native进程序号>:<原toolID>`。这样受控重启进程复用 item_0 不会吞掉新的真实调用；不是更换业务/供应商请求身份。审计 ID 最多160字符，原活动卡 ID 仍96字符。

结束后发唯一 sandbox.tool_summary，数字映射为 submit_count=started、result_count=completed、failed_attempt=failed、used=unknown+cancelled、total=open、requested=dropped、expected_count=started。无open/unknown/cancelled/dropped时 outcome=completed；失败次数仍保留并由验收判定，summary completed 不等于业务成功或零错误。异步收集线程在2秒排空期限内未结束时，summary明确incomplete。未有summary、零实际调用、未闭合、unknown或截断不能算过程passed。

## 有界性及事务

单执行最多4096条工具start/end、至少保留8192字节用于原收尾与summary；仍受 SANDBOX_EVENT_BYTES 默认2MiB/最大16MiB总Journal预算。超限停止记录额外工具事件并累计dropped，不重复执行原脚本。跨进程activity文件也受同一字节额约束，非阻塞文件锁保护追加，竞争/写入错误另建固定零字节.gap标记并使summary unknown，不阻塞已受理工具；到限写一次gap标记并封满剩余空间，不能无界增长。单记录最多2048字节，读取沿原4096字节行上限。Journal工具map最多4096项，宿主单批工具日志缓冲最多4097条（含summary）。

宿主沿既有会话→media job→sandbox_agent_jobs锁序；原 sandbox_agent_jobs 单表唯一job_id查询增加读取execution_id，没有增加查询。工具记录必须匹配原 execution_id、execution_revision和连续sequence，call_id必须带该原execution前缀。telemetry中的conversation_id/turn_id/job_id来自锁定的SQL行，不能使用沙箱或调用方伪造的关联字段。批次全部通过校验、原cursor提交后才输出日志；不为每个工具增加conversation_events INSERT或SQL查询。用户进度仍沿原聚合写入。

仅工具事件批次固定4条SQL：会话锁1读、media.owned原租约锁1读、sandbox_agent_jobs原游标/修订/执行锁1读、cursor1更。1对和32对实际工具事件均测得4条。新增列所在SELECT的EXPLAIN使用唯一job_id索引、const/ref、估计最多1行；无JOIN、N+1或扫描。其他原text/issue/progress事件的既有SQL成本未改变。没有Redis键或新池；不将该小规模证明称为十万用户验证。

## 恢复矩阵

| 边界 | 结果 |
| --- | --- |
| 重复获取原journal | 原cursor跳过；不重复telemetry，不重执行工具 |
| sequence缺口/旧revision/错误execution | 整批回滚，无工具telemetry、cursor不前进 |
| SQL异常/失租 | 原事务拒绝，提交前不发工具日志 |
| 取消 | 维持现有停止发布语义；不能靠聚合活动推断未记录工具已取消或成功 |
| 并发Worker读取同批 | 原锁串行，仅一次cursor前进及工具日志投影 |
| 原脚本退出非0/超时 | 保留真实exit_code/failed；后续成功不抹掉早期失败 |
| 进程退出、缺结束、未知结果 | open/unknown或缺summary；验收needs_review，不重执行补证据 |
| 日志/文件字节或条数到限 | dropped/gap、summary unknown；无界日志不会继续增长 |
| cursor提交后、telemetry输出前退出 | SQL事实已提交但日志存在不可恢复缺口；验收needs_review，不能将游标成功冒称日志齐全 |
| 已下发旧runtime | 保持原执行脚本/身份，不中途替换或重跑；缺新事件的旧执行仍需核查 |

该投影是可观测性证据，不是新的业务权威。未建立日志持久事务outbox，故保留提交后日志丢失边界；验收器必须检查真实调用配对、每execution唯一summary和全部计数，不能只相信summary或最终成片。

## 验证范围

专项 `test_v6_sandbox_tool_events` 用真实本地MCP进程/Python/Bash证明原requestID、0/7/124退出码；Claude/Codex流为显式受控夹具，验证不猜成功、同ID重复、重启命名空间、未闭合和字节边界，不是云端模型证明。原 `test_task_activity`、`check_code_tool_diagnostics`、`test_sandbox_security` 同跑。

`check_v6_sandbox_tool_events.SandboxToolSQL` 使用隔离MySQL，覆盖同批两连接竞争、回滚/取消/旧租约/旧revision/错execution、SQL权威turn、重复summary、1对与32对同4条SQL及实际EXPLAIN。原diagnostics/activity SQL回归同跑。日志保存在私有 `.data/source-migration/v6-sandbox-tool-runtime-final4.log` 和 `v6-sandbox-tool-sql-final.log`。首次原activity测试仍要求旧字段集合的失败保留于 `v6-sandbox-tool-base-tests.log`；修复的是最终协议断言，不增加运行时旧格式兼容。

最终本地运行时回归36项通过（6.250秒），隔离SQL回归19项通过（11.710秒）；包括真实跨进程文件锁竞争不会阻塞、缺证据留下固定gap标记。

生产未部署；三种真实沙箱E2E由统一采集器另行验收。没有云端或付费调用，不能把受控native事件流当作真实Claude/Codex通过。

统一过程验收补充：`tests/v6_sandbox_hooks.py` 将实际 `sandbox_agents.commit_events` 调用接入 DirectToolEvidence，并把每条真实内层host start/end按原call_id、原日志SHA加入调用声明。host end补固定 `result_category=sandbox_tool_result`，只表示结果类型，实际outcome/exit_code保持不变。回滚案例保留3次真实参数错误及1次失租异常并逐项声明，不能通过隐藏错误日志放行。

`SandboxToolSQL` 5个selector经独立 `run_unit` 采集全部过程passed（最终1.672秒）：实际tool事件分别6、8、14、6、70条，故障案例准确4个预期错误，其余0错误。1/32对比较使用同一真实conversation/turn下两个准确job，仍各4业务SQL；首次两个独立会话导致外层采集缺证据的needs_review结果保留为 `v6-sandbox-process-report-initial-needs-review.json`，没有回填或伪造历史日志。最终证据为私有 `v6-sandbox-process-report.json` 与 `v6-sandbox-process-run.log`。这些selector可登记为isolated/direct_tools、agent_required=false；不能用作真实模型选择工具的证明。

另一联调由模板验收器实际执行本地code_tool MCP子进程→Journal工具事件与summary→隔离SQL commit_events重复提交→只3条原host日志→EditCapture双collector复核；27项采集/下载测试通过（3.333秒，`real-edit-process-tests.log`）。仍无真实云Harness调用；完整云端E2E及既有执行缺日志保持其独立结论。
