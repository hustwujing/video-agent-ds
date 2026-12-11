# 2. 分布式协议与租约

## 当前协议

- 同类型服务读取相同环境配置；集群额度由 `shared.runtime_config.allocation()` 按“集群总量 ÷ 部署数”向下取整，余数不分配。
- `conversations` 与导演投影使用同一个 lease token 和同一个截止时间；`shared.lease.heartbeat()` 在同一事务续期，投影 token 不匹配时权威续期也必须失败。
- `media_jobs` 通过 `lease/lease_until` 领取，过期后其他 Worker 可恢复；每次写终态都重新验证租约。
- Redis Streams/发布订阅只唤醒领取者或 SSE，MySQL `SKIP LOCKED` 和低频兜底保证信号丢失后仍能推进。
- 导演调度使用 `director_owner_queue`、`director_conversation_queue`、`director_queue_usage` 两级投影，实现账号公平、同对话串行和集群并发硬上限。
- 队列准入使用独立 `queue_admission_usage`；6 个 SQL 触发器维护 insert/update/delete 和 owner/category/source 变化，不能以运行并发计数替代已受理队列数量。
- Harness 常驻并由池管理；会话关闭释放会话环境，不关闭共享原生进程。进程死亡由监护逻辑拉起，未确认副作用的轮次不自动重放。

## 不变量

1. 同一对话同时最多一个有效导演租约；同一媒体任务同时最多一个有效 Worker 租约。
2. 每次领取、续租、完成、取消都必须携带并校验原 lease token；只按业务 ID 更新不构成 fencing。
3. 权威表与调度投影的更新必须位于同一 MySQL 事务，或者有可验证、可重建的对账流程。
4. 集群配额不能仅靠每实例本地计数。进程本地池只限制本机资源，MySQL 投影/锁负责全局不超额。
5. Redis 消息可以重复、乱序或丢失；消费者必须按数据库状态幂等处理。
6. 迟到的外部返回只能修改创建它的 attempt/execution。不能因为任务 ID 相同就接纳旧沙箱、旧 leader 或旧请求的结果。
7. 领取到过期任务时先按协议恢复或终止原尝试，不能直接把状态改回 queued 后盲目重做。

## 身份与配置的区别

- 禁止配置永久实例编号、实例专属限额或“编号 1 处理余数”。
- 允许进程随机 token、PID、lease token、allocation token、execution ID；它们是短期 fencing/观测身份，不参与容量分配。
- `XIAOBAI_SERVICE` 只表示角色；相同角色共享配置和角色日志，不读取 systemd `%i/%N`。
- 节点状态表中的 `node` 是每次进程启动生成的随机观察 token；PID 仅用于展示和本机失效缓存判断，不得成为任务归属或容量分配前提。

## 事务后唤醒

- 使用 `db.wake_after_commit`、`db.wake_media_after_commit` 和 `cur.changed_conversations` 收集通知目标。
- 通知只能在事务 commit 后发布；回滚事务不得留下“任务已就绪”信号。
- 收到通知后仍须重新查询并持锁领取，不能把通知正文当权威状态。
- 发布失败不回滚已提交业务事务；低频轮询必须最终发现任务。

## 超时和接管

- 租约时长必须大于两倍心跳间隔，配置启动时由 `runtime_config.validate()` 检查。
- 沙箱准备墙钟到期后停止续租；接管者先回收旧 attempt，并确认 `execution_id` 为空后才能自动重试。
- `sandbox_allocation_attempts` 的 token 在创建前持久化。SDK 返回后先登记原 attempt，再检查当前租约、重试代次和 attempt 状态；过期或被回收的分配不得接管。未知分配保持清理和容量占用，不能借重试跨过配额。
- 已提交上游生成、已绑定沙箱 execution 或副作用状态为 `unknown/accepted/completed` 时，接管者只能查询、对账、回收，不能重新提交。
- 取消和超时也必须走 fencing；旧 Worker 即使晚返回，也不能覆盖取消或新修订。
- 清理失败使用独立 cleanup 状态和退避，不占用“任务已完成”的业务判断，但继续计入沙箱容量直到清理完成。

## 投影与对账

- 投影必须能从权威表离线重建，并有只读审计脚本发现 head/count/token 漂移。
- 软删除完成时必须同步退役对应的 ready 调度投影；领取发现权威会话已提交删除时，每次最多有界清理 8 条孤儿投影后继续领取。`SKIP LOCKED` 未取到的存活会话只视为锁竞争，禁止误删投影。
- 在线请求不得为“顺手修复”执行全表重建；单行可证明安全的自愈也必须在相同锁顺序下完成。
- 重建脚本必须停写、持排他维护锁、创建完整备份并在事务中校验；不得把“当前没有排队任务”当作写入隔离。
- 维护授权丢失后，新连接、迁移入口和嵌套维护都必须拒绝继续操作；不能等上下文退出才报错。心跳必须同时验证原 token 与未过期状态，不能续活已经失效的维护租约。断链、SIGKILL、SIGSTOP/SIGCONT 的实测入口见 `tests/check_distributed_faults.py`。
- 对账报告区分 warning 和 error，不能自动删除无法证明安全的历史状态。

## 并发测试要求

- 至少覆盖两个独立数据库连接竞争同一任务、不同账号竞争全局额度、同账号不同对话并发、同对话串行。
- 覆盖心跳与完成、取消与完成、租约过期与迟到返回、leader 切换与旧 RPC 返回。
- 断言不仅检查最终状态，还要检查全局计数、账号计数、投影、事件和引用计数没有漂移。
- 测试配置必须与生产一样对同类型实例完全一致。

实现锚点：`shared/lease.py`、`shared/turns.py`、`shared/director_queue.py`、`shared/media.py`、`edit-worker/aliyun.py`、`shared/material_indexer.py`。
