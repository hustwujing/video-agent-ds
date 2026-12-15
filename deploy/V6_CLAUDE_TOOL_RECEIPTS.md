# Claude 原生工具回执判定

2026-12-16 针对性云沙箱剪辑中，Claude 成片内容与脚本检查通过，但两个 Write 被记录为 unknown，统一过程验收失败。原报告 `v6-harness-final-claude-746b455bec4643bd8cb46ef5831a973c` 保留失败；原生 stdout 已被适配器消费，保存的规范化事件不足以还原这两条回执的所有原字段，不能倒推改判历史。

代码核查发现 `sandbox-runtime/runner.py::native` 将缺省的 `is_error` 作为 unknown。[官方工具回执说明](https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls)规定此字段可选，成功示例省略它，空 content 也合法。[API 字段说明](https://platform.claude.com/docs/en/api/php/messages)规定异步 status 的 running/completed/failed 及其与 is_error 的互斥关系。修复只改变实际收到 tool_result 后的分类，不以退出码、最终文字或成片存在补造工具成功。

| 实际回执 | 判定 |
| --- | --- |
| 无 status，is_error 省略或严格 false | completed |
| 无 status，is_error 严格 true | failed，保留原有有界脚本诊断 |
| status=running | 保留原调用，不结束活动、不删除原工具名称 |
| status=completed/failed | 按原身份记录终态，failed 保留诊断 |
| 非法值、未知 status、status 与 is_error 同时存在 | unknown |
| 无结果、错误/缺失调用身份、事件预算超限 | 原不完整判定继续生效 |

修改不改变工具授权、原 execution/revision/native_call_id、去重、Journal 上限、任务状态、取消、租约、供应商提交和重试。DeepSeek/Codex 解析分支不变，无新增 SQL/Redis/网络请求、配置、连接池、后台轮询或副作用；不要求重新执行十万用户到达压测，也不把本次协议验证称为容量认证。已经下发的 bundle 保持原字节，后续新任务获取修订运行时。

本地验证涵盖省略成功标记、空结果、显式失败、非法布尔值、running 后完成/失败、一直 running、缺失结果，以及既有跨执行身份、预算超限和迟到回执保护。云端验证须在提交推送、备份并发布后以新的 Claude 剪辑身份执行；旧付费请求不重放，旧失败报告不覆盖。发布前核对在途任务，备份配置和代码、检查 Nginx；只重启需要重新加载运行时源的媒体 Worker，逐实例验证同角色配置相同及实际版本。回退使用备份代码，不改业务数据，不中途替换已下发脚本。

提交前实际结果：运行时工具事件、活动、安全、任务契约和准备恢复共 59 项通过；首轮新增断言误读 Journal 字段名而失败，修正为原 operation 后通过，未修改业务门槛。独立真实本地子进程的 12 情形与过程检查见 [原生协议验收](V6_CLAUDE_NATIVE_PROTOCOL.md)。编码规范及 1185 条既有 SQL/DDL 源码审查门禁通过。另有 9 个自有清理过程 Case 通过、10 条测试 SQL 计划验证；登记总数 1026，原 1016 项逐字段相同。浏览器入口 16 项业务通过但原过程 hook 缺口仍为 needs_review，不计作完整通过或云端证明。
