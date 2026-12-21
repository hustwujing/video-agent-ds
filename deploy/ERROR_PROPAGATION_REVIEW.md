# 错误传递发布检查

按异常来源抽查调用方、任务记录和用户提示。以异常处理器扫描定位宽泛捕获、转抛和空返回，逐项检查是否有更具体的上游证据。扫描目录包括 api、shared、两个 Worker、model-gateway 和 experiments/video-agent/core。静态命中数不能作为测试通过数。

|路径|故障注入和断言|用例模块|
|---|---|---|
|编剧、分镜|已完成但产物不合法，保留原回执并阻止重发|check_scriptwriter_tools、check_v6_storyboard_tools|
|检索和识别|HTTP 200 内含错误、截断、策略拦截、缺输出均不得按成功处理|test_vision_stream|
|检索台账、分段视频|区分未确认、已返回但保存异常和分段合并失败，检查原请求调用次数|test_failure_propagation、check_v4_discovery_models|
|CLI、MCP|损坏信封、字段缺失、重复工具请求、伪造任务身份，核对安全原因和父任务编号|test_failure_propagation、test_sandbox_recovery|
|剧本、模板、媒体|分页损坏、附件读取与上传失败，检查用户提示与内部定位信息隔离|check_writer_pages、test_template_original、test_interaction_media_upload|
|生成、沙箱|明确拒绝和未确认分别处理，恢复不得重复付费|test_generation_receipts、test_sandbox_failure_semantics|

发布前在隔离库运行数据库用例和十万到达测试。检查活跃任务、租约、未决请求、版本和 Nginx，备份配置及变更文件。无需改表或新增配置。更新导演和媒体 Worker，滚动 API。复核服务、版本、健康及新增失败。排查 discovery.request_failed 和 discovery.receipt_unconfirmed 时按 job_id、request_key 关联，不输出请求正文。回滚恢复备份代码并重复服务检查，保留任务、回执和对账记录。

历史裸 ValueError 仍可能表达参数校验，新增模型和存储边界必须在来源处生成结构化错误。隔离测试不能证明所有供应商线上返回格式。

## 检索与参数纠错补充检查

同步更新导演、媒体 Worker 及其 CLI。无新增配置、数据库访问或外部调用。新校验仅遍历已有字节上限内的回执，不另存正文。回滚时恢复相同版本的 shared 和导演工具，保留原台账。用 test_vision_stream 验证空来源、错误嵌套、拒答和 HTTP 状态，用 test_failure_propagation 验证恢复不重发，用 test_sandbox_recovery 验证重复输入保留首次原因及纠错次数上限。
