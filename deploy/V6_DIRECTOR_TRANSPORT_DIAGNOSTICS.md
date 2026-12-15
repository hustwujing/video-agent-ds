# V6 导演传输错误诊断

原真实隔离 native SDK 断连用例中，`model.http.stream_error` 只有旧 code 与异常位置，`model.http.end` 缺少错误阶段和原因。结果账本仍正确保存 unknown，但过程审查无法仅凭这两条原日志精确判断故障。此次补齐真实事件，不以测试汇总覆盖原错误。

两个事件沿用原 request、HTTP status、response_bytes 和异常类型/位置。异常事件增加规范化 error_code、error_phase=model_request、固定词表 reason、request_sent；end 仅在原 code 非空时提供错误阶段和原因，并明确 side_effect_state。HTTP 明确拒绝与未知状态、发送前失败与发送后中断、完整结果后的交付失败分别保留；成功不制造错误字段。日志没有正文、提示词、凭据或任意异常字符串。

仅改变 DSH 模型代理的既有事件字段；API、媒体、Indexer、网关、数据库/Redis、租约、请求账本、模型准入、超时/重试及配置不变。无新 SQL、远程调用、轮询或成功路径日志条数，固定字段数量与长度有界。代码不执行新重试、不允许 unknown 换身份；不把该局部诊断验证当作新的十万到达认证。

`tests/test_director_transport_diagnostics.py` 的 4 项测试使用实际 loopback HTTP 与 Relay，SQL账本和上游为受控边界：断连后原请求 unknown 且仅一次发送、预连接拒绝零上游请求、429/503 保留不同结算语义、成功无错误分类，并检查日志不包含测试密钥或提示词。4 项通过（0.517 秒）。安装的 native SDK 与真实隔离 SQL 用例由 `RM-DIRECTOR-RELAY-004` 单独验证，不能以这里的受控账本替代。

发布前按清单记录任务和原模型请求、备份配置并重新 fetch/合并其他窗口。先提交推送，再从干净确切提交同步；所有 DSH 实例使用相同代码/配置并一起更新。当前真实生成验收结束前不重启或同步其运行源码。发布后核对服务/实际配置、原身份及新日志；保留原失败与缺字段证据，不重新提交原 unknown 请求。
