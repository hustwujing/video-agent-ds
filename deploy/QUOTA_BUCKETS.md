# 对话、媒体准入和导演执行分桶

五类准入各用 16 个独立逻辑桶。导演执行另用 16 个桶。桶是 MySQL 协议，不绑定实例。沿用 QUEUE_*_LIMIT 和 CLUSTER_DIRECTOR_CONCURRENCY，集群额度 L 的第 i 桶容量为 (L+15-i)//16，i 从 0 开始。所有实例配置一致，实例本地上限仍向下取整。无新增服务或配置。

同类同账号先锁账号，用 CRC32 选首桶。导演领取保留原账号及会话锁。两条路径都按唯一索引点查，遇满或锁竞争只再查至多 15 个键，SKIP LOCKED，最多返回一个桶。全部不可用时准入返回 503，导演等待下一轮领取，账号超限仍返回 429。热点账号仍受串行保护。高占用时可能暂时少接，禁止绕过计数或重放请求。媒体执行和外部供应商配额不变。

## 发布与恢复

1. 检查所有写实例、在途任务、数据库空间、配置备份和 nginx -t。停全部写入，禁止新旧版本混跑。配置数据库管理员环境和 PYTHONPATH 后，在项目根目录执行 python scripts/migrate_quota_buckets.py --backup-dir "$XIAOBAI_DATA/新备份目录"。脚本持维护屏障，先快照，再按现有任务分配桶，切换六个触发器并核账。每类最多读配置上限加一行，按主键每批最多 256 条更新。降额前先排空超额任务。
2. 失败保持停写。确认屏障后使用新目录重入，保留第一次完整快照。需要回退时用 shared.maintenance.restore_into_empty 将第一次快照恢复至空库，核验计数、触发器和历史数据，配套旧代码切库。恢复写入后禁止直接覆盖新数据。
3. 核对 80 个准入桶、16 个执行桶、账号及任务投影、租约与未决请求，执行 shared.v4_schema.require_ready 和 shared.admission.audit。启动后核对全部实例、实际配置和入口。禁止通过重新提交或取消用户请求验证。

隔离回归运行 tests/test_quota_buckets.py、tests/run_mysql_queue_checks.py 和 tests/run_ultimate_100k.py --preflight。千用户预检不能证明十万并发。
