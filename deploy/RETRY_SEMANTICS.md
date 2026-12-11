# 全链路重试与副作用语义

重试以“是否已产生外部副作用”为第一判断，不以异常类型或一句 `retryable` 代替完整状态。所有自动重试都有配置上限、稳定任务身份和结构化日志。

| 阶段 | 副作用状态 | 自动行为 | 禁止行为 |
| --- | --- | --- | --- |
| API 尚未受理 | none | 客户端携带原 request_id，按 Retry-After 抖动重试 | 新 request_id 重复入库 |
| MySQL 已受理 turn/job | accepted | Worker 通过原 ID、租约和检查点恢复 | 客户端重新创建业务任务 |
| 导演工具参数错误 | none | 修正参数后同一轮最多 `DSH_TOOL_CORRECTION_RETRIES` 次 | 原样重复相同参数 |
| 导演工具临时依赖错误 | none | 已知白名单错误原参数最多 `DSH_TOOL_TRANSIENT_RETRIES` 次 | queue_busy 时自旋、权限错误重试 |
| 素材权限／精确版本缺失 | none 但条件不变 | 硬阻断，等待权限、素材或用户输入变化 | 改路径猜测、回退旧版本 |
| 沙箱准备失败 | none，execution_id 为空 | 同一 job 回收原沙箱并有限重建 | 新建第二个业务 job |
| 沙箱模型／脚本执行 | accepted | 同一沙箱内按工具与预算修正；超时强制回收 | 宿主重放已启动 execution |
| 视觉识别建连抖动 | none，尚未发送 | 在同一总时限内重新建连 | 请求已发送后盲目重提 |
| 视觉识别已发送后超时 | unknown | 终止本次等待并回退／提示；记录 unknown | 自动发起可能重复计费的新请求 |
| 生成提交前容量不足 | none | 同一媒体 job 等待名额 | 创建新媒体 job |
| 生成已受理 | accepted | 只轮询原 provider task_id | 换幂等键再次提交 |
| 生成提交结果未知 | unknown | 对账原请求键／任务号 | 盲目补提、重复扣费 |
| 生成已完成但回收失败 | completed | 只重试下载、校验和保存 | 再次生成 |
| BOSS 传输抖动 | none／幂等对象键 | SDK 在 `BOS_RETRIES` 内重试 | 换对象键制造副本 |
| Redis 通知失败 | MySQL 已 accepted | 保留 MySQL 结果，低频扫描恢复 | 回滚已受理业务 |
| Milvus 检索失败 | none | 返回明确 503，用户查询可稍后重试 | 回退 MySQL LIKE 或旧索引 |

## 导演改参规则

- 仅 `invalid_input + input_validation + side_effect_state=none` 进入自动改参，默认最多 5 次。
- 每次失败记录参数指纹；相同指纹再次调用立即返回 `tool_same_input_rejected`。
- 权限、素材未绑定、系统包缺失、确认门缺失属于条件未变化，不进入改参。
- accepted/completed/unknown 会熔断原提交工具；可改用状态查询或对账工具。
- 用尽次数才向用户说明缺少的输入，不要求用户发送无意义的“继续”。

## 网络抖动边界

连接建立前可以安全重试，因为没有请求字节离开进程。请求发送后即使没收到响应，也可能已经消耗额度或产生任务，必须按 unknown 处理。视觉识别的 `VISION_CONNECT_RETRIES` 只覆盖 DNS/TCP/TLS 建连；共享原始总时限，不把每次重连变成新的完整超时。

## 验证

- `RM-RETRY-001`：同一导演 turn 第一次单镜参数格式错误，第二次改参成功；turn 数保持 1，media job/approval 均未新增。
- 单元回归覆盖相同参数拒绝、unknown 副作用熔断、连接前抖动成功恢复、发送后超时不重提。
- 既有队列、沙箱、provider、BOSS、Redis、Milvus 和 VLM Case继续验证各自身份与上限。
