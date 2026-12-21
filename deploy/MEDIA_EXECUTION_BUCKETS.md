# 媒体运行配额与共享锁优化

本次更新 API、导演、统一 Media Worker、模型网关和素材索引共用的 SQL 协议。无新增服务或配置，实例预算仍向下取整。前置版本已使用[对话与任务准入桶](QUOTA_BUCKETS.md)。[排查记录](CAPACITY_REVIEW_20261221.md)描述的是改造前状态。

## SQL 与恢复边界

| 路径 | 索引、锁和最坏边界 | 一致性与恢复 |
|---|---|---|
| 媒体首次领取 | 每个候选一个事务。media_jobs 按唯一 ID 跳过竞争，随后锁账号、类别账号投影、任务投影、执行桶和资源桶。过期和正常两组各最多 MEDIA_CLAIM_SCAN_LIMIT 个候选 | 未成功的候选释放锁后才试下一个。失败回滚，租约、两个桶号和计数一起提交 |
| 执行和沙箱 | media_queue_usage 的唯一键为 category、bucket，media_resource_usage 为 resource、bucket。每种 16 行，有限额时哈希首选再查最多 15 个其他键，SKIP LOCKED。编辑只按哈希计数 | media_jobs.execution_bucket 和 sandbox_bucket 是原始归属。队列投影可重建。终态按原键带正数保护扣减，cleanup 期间保留沙箱名额。迟到回执仍须验证原租约 |
| 模型预留 | sandbox_agent_jobs 唯一任务先于网关全局锁，原任务去重与预算检查在内，集群 started 和 unknown 各最多 GATEWAY_INFLIGHT_LIMIT。扣款时复核授权期限 | 拒绝、过期和预算失败均回滚。导演原有会话锁和短准入锁保留 |
| 供应商 | media_admission 唯一键 upsert 取得排他锁，四项限额用一次查询的四个各自有 LIMIT 的索引子查询。输入身份编码在锁外 | 保持全局和分域在途、滚动分钟限制及拒绝顺序。未知回执不得重投 |
| SSE | uk_sse_quota_scope 最多读分片数加二行。无空桶时按 ix_sse_active_scope，每批至多 16 个过期端点、每桶最多一行。无过期时不建键 | 非锁定探测只筛候选。原分片、账号、会话锁下复核，保留批量回收、过期和迟到关闭协议 |
| 索引 | 全局唯一键按 token 和有效期每次复核。剩余期限进入 90% 或单次操作预算加一秒时续租，取较大门槛 | 主循环仍执行条件抢租，远端操作前后的所有权校验保留，失主立即退出当前操作 |
| 准入诊断 | 选桶失败后按 16 个键取快照。仅已提交量低于限额时，再做一次同范围跳锁当前读 | 有新空位才按锁定结果授权。日志 total 是快照值，used 为可见占用，locked_slots 为不可用桶的容量，blocked_count 为两者之和。排队超时单列 |

## 停写迁移

1. 核对分支、发布文件、空闲任务、租约、未决请求、磁盘、配置备份和 nginx -t。停止全部写实例。保留第一次完整备份和原发布版本，禁止新旧服务混跑。
2. 在项目根目录用临时维护账号执行 PYTHONPATH=. python scripts/migrate_media_buckets.py --backup-dir "$XIAOBAI_DATA/唯一备份目录"。维护屏障内先快照，检查列及唯一键后原地加列并切换索引。按 ix_media_admission_age 读取运行任务，按 ix_media_claim 和 ix_media_cleanup 分别读取沙箱运行及终态清理。每支最多额度加一，编辑按队列配置界定，超限停写退出。按主键稳定分配，保留 mtime，逐桶核账。DDL 可重入。
3. 执行 scripts/audit_db_projections.py、运行账号 require_ready 及 admission.audit。确认 64 个执行桶和 16 个沙箱桶、维护屏障打开、实例与入口健康、索引版本无落后。观察拒绝原因、迟到回执与清理。
4. 中断后保持停写，保留原始快照，排障后使用新目录重入。如须回退，用 maintenance.restore_into_empty 在空库恢复首次快照，核对 SHA、行数、业务指纹、触发器和任务状态，再以旧代码和配置切回。恢复写入后禁止直接覆盖新增数据。

## 隔离验证

tests/test_capacity_paths.py 覆盖旧表重入、清理保留、续办无类别锁、网关跨任务、SSE 满载和索引失主。tests/run_mysql_queue_checks.py 覆盖账号、租约、取消与回滚。tests/run_ultimate_100k.py 以 10 万 HTTP 用户、4 个浏览器页面、受控外部服务验收，容量 3。必须实际观测已提交满额，每次桶竞争须核实已用量加锁定容量等于 3，并逐条关联完整 503。验收包含三种任务完成、释放、接替、工具路径和过程日志。该测试不证明十万任务同时获准或真实云供应商吞吐量。
