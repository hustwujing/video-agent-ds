# 4. 任务、队列与状态机

## 准入层次

1. API 本地速率/并发门在鉴权查库前执行，保护 HTTP 线程和 SQL 连接。
2. MySQL 事务检查账号和集群有界队列、最老等待时间及上游在途额度。
3. Worker 本地线程/Harness/轮询池限制单进程资源；MySQL 投影保证集群配额。
4. 上游供应商自己的排队属于已接手任务的处理时间，不伪装成本系统 queue wait。

个人额度满返回 429，集群容量/队列满返回 503，都带 `Retry-After`。拒绝意味着任务未受理，客户端必须保留内容和原 request ID。

## 队列边界

- 对话、生成、剪辑分别有集群数量上限和最大等待时间；所有控制值在 `runtime_config` 中配置。
- 准入计数必须由任务状态事务维护或有等价原子投影，禁止每次提交扫描十万活动任务。
- 过期任务优先退队，不能因账号并发或沙箱容量已满而永远无法进入失败终态。
- 队列上限不是吞吐承诺。容量按稳定完成速率 × 可接受等待时间制定并经混合负载压测。
- 已受理任务的状态、取消、结果和下载需要保留控制通道额度，不能被新提交耗尽。

## 导演状态机

`turns.status` 的主要状态为 `queued → running → completed/failed/cancelled/interrupted`。

- 同一对话按 `sequence_id` 串行；账号间由 owner 投影按 `last_started` 公平选择。
- 领取时同时锁账号投影、对话权威行、队首 turn 和集群 usage；任何一个不满足都不能部分加计数。
- 外部消息等待 deadline 源于原始 `created_at`，推进到队首不能重新获得完整等待期。
- Worker 中断后，正在执行且副作用未知的导演 turn 标记 interrupted，不自动重放工具。
- finish 事务同时更新 checkpoint、turn 终态、素材引用、对话租约、调度投影、事件并唤醒下一条。
- 已软删除或缺失权威会话的 ready 投影不得参与公平排序；领取路径按固定上限自愈孤儿投影，删除后台在终态再次收敛投影与账号计数。

## 媒体状态机

`media_jobs` 持久化 `status`（queued/running/终态）和更细 `phase`。当前重要阶段包括 queued、allocating、executing、await_provider/await_sandbox、recover_provider、cleanup、done。

- 生成与剪辑使用不同 admission pool；观察已提交远端任务使用 poll pool，不能占满新任务提交线程。
- 每次 pause 释放租约并设置 `next_at`；恢复者使用原 provider task ID 或 sandbox execution ID。
- 完成事务同时写结果、assets、conversation event、workspace、引用释放和能力撤销。
- cleanup 是资源回收状态，不等于业务仍未完成；但未清理沙箱继续计入容量。
- 同一对话的“修改当前 agent_edit”使用 revision fence 更新原任务；独立新媒体任务仍受当前单活动任务约束。

## 重试分类

- **提交前失败，side_effect_state=none**：可以按退避重试。
- **已接受 accepted**：只轮询原任务，不重新提交。
- **已完成 completed，但回收失败**：只重试 collection。
- **未知 unknown**：必须按幂等键/供应商记录对账，禁止为释放队列盲目重提。
- **沙箱准备阶段且 execution_id 为空**：回收原 attempt 后可按配置创建新沙箱。
- **execution_id 已存在**：不自动重跑模型，先读取回执和事件。

自动重试必须有次数/墙钟上限、退避和用户可见阶段。重试次数不是“直到成功”。

## 取消

- queued 任务可在事务内直接进入 cancelled，并释放投影、引用和事件。
- running 任务先写 `cancel_requested`，由持租约 Worker 或恢复者完成上游核对和资源回收。
- 取消不能删除已完成且已交付的产物；上游已受理时应继续核对可回收结果。
- 旧 Worker 的迟到结果必须被 lease/revision/execution fence 拒绝，不能覆盖取消。
- UI 显示“正在取消”直到服务器给出终态，不可仅在本地隐藏卡片。

## 用户可见时钟

- `queue_wait_ms`：数据库创建到首次领取，首次领取后冻结。
- `processing_elapsed_ms`：首次领取到终态，跨 Worker 不重置。
- `workflow_elapsed_ms`：原始用户消息到接续结果，包含确认等待。
- `duration_ms` + `timing_scope=worker_attempt`：单次 Worker 尝试，不能冒充全任务耗时。

实现锚点：`shared/admission.py`、`shared/turns.py`、`shared/media.py`、`shared/workflow.py`、`edit-worker/main.py`。
