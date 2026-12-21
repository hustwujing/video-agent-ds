# 跨服务错误传递清单

[HTTP 回执](API_RECEIPTS.md)单独登记。首批覆盖统一 Media Worker 向云沙箱发送的命令。后续分批审计沙箱事件及产物、供应商、媒体调度、导演、子 Agent、MCP、模型网关、素材、分布式队列与基础设施。未登记项仍待核验。

## 沙箱命令

| 步骤 | 调用位置 | 用户可见步骤 |
|---|---|---|
| network | agent_job.restrict_gateway | 网络配置 |
| capabilities | aliyun.stage_runner | 运行环境探测 |
| dependencies | agent_job.stage_runtime | 媒体依赖检查 |
| harness | agent_job.stage_runtime | Agent 环境检查 |
| unpack | agent_job.stage_runtime | Agent 安装包解压 |
| launch | agent_job.run | Agent 启动 |

SDK 子进程只传分类及可选数字退出码。父进程按固定步骤生成 OperationError，sandbox_step 保留原错误。edit-worker/main.py 在原租约下调用 media.finish，结果包含 message 和 error.public()，供任务查询及事件消费。取消、失租优先。日志按 job_id 和 command_step 定位，不记录命令、凭证或原始输出。

| SDK 证据 | 错误码 | 处置 |
|---|---|---|
| RateLimitException | sandbox_command_resource_exhausted | 提示限流或额度已满 |
| AuthenticationException | sandbox_command_unauthenticated | 提示鉴权失败 |
| InvalidArgumentException | sandbox_command_invalid_argument | 提示沙箱拒绝命令参数 |
| CommandExitException | sandbox_command_exit | 前台准备失败，展示具体步骤和退出码 |
| 启动超时、断连、缺失或无效回执 | sandbox_launch_unconfirmed | unknown，按原 execution 和 revision 观察，远端启动目录防重 |
| 前台命令超时或断连 | 原步骤异常 | 沿用准备期限和原任务观察预算 |

前四种不自动重发。命令失败不证明实例已删除，分配名额仍走原清理及到期对账。原任务未知不允许重新创建。验证见 test_command_contracts 和 check_sandbox_create，后者使用隔离 MySQL、本地 RPC 与真实 SDK 子进程。

## 沙箱事件

runner.read_events 分流读取 activity（工具活动）、issue（脚本诊断）和 report（主动汇报）。各流仅保留首个异常分类，终态 event_gaps 由宿主核对 execution_id 和 revision 后按白名单记录 sandbox.event_gap。日志不含事件正文。活动丢失使工具证据汇总为 unknown，不能认定过程完整。诊断或汇报丢失不改写真实交付结果，不触发重试。

完整坏行记 invalid，半行等待写完，最终仍不完整记 truncated。超长或超过总量记 oversized，写入端报告缺口记 writer_gap，日志已满记 journal_full，已读文件消失记 missing，读写异常记 io。验证见 test_v6_sandbox_tool_events。
