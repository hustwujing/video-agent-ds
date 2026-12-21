# V6 审片与参考模型传输边界

本次独立审查发现共享视觉传输将未确认 HTTP 5xx 标为无副作用，以及 CLI 外层超时遗漏审片和参考分析。修复不增加模型请求、SQL、配置项、实例差异或自动重试；所有验证只使用隔离本地服务和子进程，不能代表生产已发布。

## 原请求分类

`shared.vision.complete/recognize` 与 `responses` 共同保留固定网关已确认拒绝的 401、403、404、429 契约，副作用状态为 `none`。其他非 200 状态（包括未确认 400/408/500/502/503）保留原请求、标记 `unknown` 且不可自动重试；不能把没有正文、没有任务号或网关错误解释为上游未受理。拒绝分类在读取错误正文前确定，不让慢错误正文把确定拒绝改为未知，也不读取／记录错误正文。

审片、参考分析与发现任务的持久账本继续根据这个原始分类结算：unknown 保留全局在途占位和原请求身份；单次审片无备用模型或二次提交。连接前失败与断流仍沿原传输边界处理，连接重试只允许实际 POST 前。父 CLI 总超时不能证明子进程没有发送模型请求，`video_read/reference_analyze` 与已有 `reference_discover/image_search` 一样返回 `cli_timeout/execution/unknown`；取消／失租仍走各自原 fence，不伪造远端取消。

SSE 的通用 error 事件不能证明原上游未受理，使用 `vision_stream_failed/unknown`。流式和非流式响应明确 `finish_reason=length` 则表示原模型已结束但文本被截断，两者统一 `vision_output_truncated/completed`；不把截断文本作为完整结果，不自动重发。错误账本保留原请求和准确失败事实，日志不保存截断正文。

两种 API 的发送后总超时、断流与传输格式错误也必须 `unknown/retryable=false`，指导先核对原请求；只有真实 POST 前的连接失败才可标为 `none`。截断诊断保留固定 `finish_reason=length`、实际 `response_bytes/output_chars`，不新增截断正文存储协议。

## 进度与配置

传输进度携带真实 `request_sent`：表示本次 POST 已开始尝试，不代表已确认远端受理。发送前的权限和租约失败仍阻止发送；发送后的进度持久化异常不能覆盖已返回的完整原响应。定向审片回调隔离与 SQL 回执验证见 [原请求保护](V6_VIDEO_REVIEW_REQUESTS.md)。

所有 CLI 显式继承宿主通过 `runtime_config.value` 校验后的六项 `ASR_*` 数值，覆盖审片、参考分析和后处理入口；不是只复制存在的原始环境字符串。`reference_analyze` 额外继承 `REFERENCE_ANALYSIS_MODEL_CALL_LIMIT/REFERENCE_ANALYSIS_TIMEOUT_SECONDS`。父子从同一配置读值，不增加实例专属阈值，不重置原任务 deadline。

## 诊断与验证

失败的 `vision.headers` 保留真实 HTTP status、原 Failure 的 `error_code/error_phase/side_effect_state` 和固定 reason；`vision.end/vision.responses.end` 同样保留原分类，transport 的 `phase` 仍表示实际等待／接收阶段。诊断不记录提示词、媒体、模型正文或凭证；宿主转发这些字段时仍绑定宿主任务身份。

- `tests/test_vision_stream.py` 用随机 loopback 真 HTTP 覆盖两种 API 的九类状态（18 个实际请求）、慢 429 错误正文、原 SSE/断流/总墙钟/连接前重试边界。
- `tests/test_cli_remote_environment.py` 精确注入父进程超时检查五类任务无重发，并启动真实隔离 Python 子解释器读取三类入口的非默认 ASR／参考预算；其他原环境与安全转发断言保留。
- `tests/check_vision_timeout.py` 保留实际 26 秒本地响应回归，防止旧短期限回归。
- TLS + MySQL 的 500/502 未知占位与不重放、失租后迟到原回执、无效 rubric 不冒充语义通过由 `tests/check_v6_video_review_requests.py` 验证；其业务／过程结果独立记录，不用公共单元测试替代统一过程 gate。

本轮公共回归实际通过 20 项（14 项视觉传输、6 项 CLI 环境），另实际 26 秒本地视觉请求通过；语法、规范链接与改动空白检查通过。私有日志为 `.data/source-migration/v6-review-transport-tests.log` 和 `v6-review-transport-timeout.log`。这些公共回归不包含云请求，也不将未执行的生产或统一过程验收记为通过。

本次没有新 SQL 或 Redis 操作，入口数、线程数、模型名额／速率和请求字节上限不变。尚未确认的 5xx 正确保留既有未知占位，不能以提前释放换取表面吞吐。生产发布须由统一维护流程发布同一代码及配置后验证，本文不授权重放任何旧未知请求。

## HTTP 状态展示与回归

两种视觉传输都将有界 HTTP 状态写入原失败消息，视频审片转换保留真实状态和排查编号指引。Chat 请求额外记录已编码请求字节数及输出预算，用于排查容量问题。未修改原错误码、请求身份、状态机、重试规则和持久化结构。历史消息不回写。

发布前备份配置、核对原任务及未决占位并检查 Nginx，依次滚动更新执行图片识别的导演 Worker 与执行审片和参考检索的 Media Worker。无需 SQL 迁移、改动额度或更新索引。核对同类型实例配置一致、原模型请求未重复、健康检查及错误日志。回滚恢复上一版文件并逐实例更新，保留原请求账本。

以隔离 HTTPS 服务注入 400、500、502，检查公开消息、持久错误和实际 POST 数。状态未决时只允许原请求对账。迟到回执、失租、取消和持久化故障复用原恢复矩阵。部署核验不得重发用户素材。
