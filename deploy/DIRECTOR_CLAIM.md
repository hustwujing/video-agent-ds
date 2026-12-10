# 10 万活动对话导演调度投影

旧领取 SQL 需要从 `turns` 活动状态聚合每个对话最早任务，再关联 conversations、账号公平状态和运行额度。活动集合达到 10 万后，即使单次返回一条，也会让每次 Worker 领取重复承担大范围聚合和关联压力。

当前改为事务内维护两级投影：

- `director_owner_queue`：每账号 ready/running 数、是否可领取、最近启动时间。
- `director_conversation_queue`：每个活动对话只保留队首 turn、顺序、deadline 和运行租约。
- `director_queue_usage`：只维护低频的集群 running 数，不在每条消息提交时更新全局 ready 热点行。

消息入库在同一个 MySQL 事务中创建或更新对话队首投影；同一对话后续消息不会增加 owner ready 数。领取流程：

```text
恢复一条过期 running 投影
→ 优先定位一条 deadline 已到期的 ready 对话
→ 否则按 owner (eligible,last_started,id) 公平选择
→ 按 owner 内 (head_sequence_id,id) 取队首对话
→ 锁账号、对话和全局 running 小行复核
→ 写 conversation lease、turn running、projection running
```

终态在原 turn 事务里释放素材引用、清除 conversation lease，并把投影推进到下一条 queued turn；没有下一条时逻辑删除投影。Worker 崩溃后，`idx_director_running_lease(state,is_deleted,lease_until,id)` 直接定位过期运行项，先修正 owner/global 计数，再按原 turn 恢复规则标记 interrupted/cancelled。数据库 lease token 仍是唯一 fencing 权威。

主要索引及最坏范围：

- 公平账号：`idx_director_owner_ready(eligible,last_started,id)`，一次读取一行；并发 claim 通过 `FOR UPDATE SKIP LOCKED` 分散到不同账号。
- 账号内队首：`idx_director_owner_head(owner_id,state,is_deleted,head_sequence_id,id)`，范围等于该账号活动对话数，不扫描历史 turns。
- 排队过期：`idx_director_ready_deadline(state,is_deleted,deadline,id)`，一次读取最早一行。
- 租约恢复：`idx_director_running_lease(state,is_deleted,lease_until,id)`，一次读取最早一行。
- 账号并发和集群并发仍复核 conversations 有效 lease 及 `director_queue_usage`，防止投影漂移突破硬额度。

隔离 MySQL 配置为 2 CPU、768 MiB 容器内存、128 MiB buffer pool、151 连接。插入 100100 个活动对话后，投影迁移耗时 14.64 秒、迁移进程最大 RSS 148376 KiB；300 次领取 P50 5.27 ms、P95 6.16 ms、最大 22.74 ms。16 路并发争抢在集群额度 3 下准确领取 3 个，未出现同对话重叠或超领。

上线迁移必须停 API 和全部 Worker，先执行 `scripts/migrate_director_projection.py`。脚本按 `turns.sequence_id` 稳定游标分页读取、应用内选每个对话队首，再批量读取 conversations 和 owner_dispatch，不在运行路径引入 JOIN。迁移数量不一致则回滚数据事务并阻止启动。
