# V6 剪辑过程证据复核

本次只修正验收采集与身份判断，不修改服务、SQL、模型请求、沙箱执行或生产数据。真实产物通过不抵消过程中间脚本失败，原付费请求不得因采集器修复而重跑。

## 身份与统计契约

- 主导演 relay 与沙箱 gateway 使用不同请求账本。编辑验收只在 DSH 原日志具有唯一 `model.http.start → director.model_result → model.http.end`、同源严格顺序、同一已由 SQL 快照确认的 conversation/turn、相同 request ID、结果一致时接纳主导演请求。最多 256 项；禁止借主导演 ID 授权 gateway 事件或 sandbox job/execution。缺失、重复、串 turn、串会话、串服务和冲突结果不能通过。
- `report_progress` 是已有专用工具，只在原导演 turn 事务发布受控进度，没有媒体提交或模型调用；编辑与 V6 工作流验收允许其真实完整 MCP 生命周期。其他未知工具仍需审查。
- 媒体完成后的 `turn.enqueued` 指向新导演 turn，不等于媒体 job 的原提交 turn。仅 media 日志、同会话、原 `origin_turn_id` 等于 job 的原 turn、目标新 turn 已存在于同一 SQL 快照时允许该接续。缺失 origin 不猜测；其他事件不适用此规则。
- 公共 collector 保留原 `origin_turn_id`，沿用身份长度／字符白名单；JSON null 不制造字符串身份。事件原字节 SHA 不变。
- `sandbox.tool_summary` 与实际完整调用按 completed/failed/unknown/cancelled 分别核对。真实失败统计正确时不再报告计数 mismatch，但失败调用、非零脚本问题数及真实错误仍独立判失败；缺调用、错误计数或不完整生命周期继续阻断。

## 实测与边界

本地 92 项通过：40 项编辑证据、14 项工作流契约及 38 项公共 collector/验收测试。覆盖主导演独立请求、跨命名空间伪用、错误 turn/会话、缺回执、逆序、unknown、真实失败计数、媒体原完成接续及错误 origin/外会话/未知新 turn/错误服务/工具事件冒充。

部署后第一轮 DeepSeek 编辑原四源按 inode/device、原起始偏移、字节数和 SHA 全部重新读取，再交给修复后的 collector；未联网、未查数据库、未调用模型。原报告未覆盖，新复核目录为私有 `.data/source-migration/v6-edit-process-recheck/original-deepseek-replay-03/`。该回放仍为 **failed**：16 次实际沙箱调用中 15 completed、1 failed；失败 `execute_python` 原 sequence 86→90、exit 1，摘要 sequence 106 的计数准确。独立成品检查 48 帧通过仍不满足零脚本问题门槛。

四个真实主导演请求的 12 条完整生命周期得到独立绑定；合法进度工具与媒体完成接续不再误报。原四源还包含其他会话／无归属错误，仍保留统一 collector 的待审信号，不在本修复中豁免。

原失败的脚本正文未包含在四源日志中，本复核只能确认实际失败身份、退出码和计数，不能从最终文件成功推断原脚本为什么出错。该回放不是新的云端业务成功或容量认证。新增验收运行须由总任务统一执行与计费，不能自动重提原任务。
