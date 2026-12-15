# 素材导出两阶段交付

导出本地 ZIP 保存成功即返回 completed 和稳定下载地址，同时唤醒独立后台上传线程。BOSS 全量大小及 SHA256 校验成功后，在同一 SQL 事务切换 result_ref 并安排本地清理；清理确认后释放保留副本占位。之后新返回的任务链接直接指向短期 BOSS 签名 URL，旧下载地址 GET/HEAD 返回 302。已打开的本机 S3 下载继续读，清理抢先于打开时只重新查询一次权威引用并跳转。

本轮改动包含 API、媒体独立传输线程、导出 SQL 协议、一个新表、配置、任务中心链接、存储盘点及测试。开发与故障验证预计 60–90 分钟，发布和真实全库验证时间取决于 BOSS 带宽；无模型、沙箱或付费生成调用。原素材、历史任务及 BOSS 原件不删除。

## 不变量和恢复

- `material_export_jobs` 仍是用户任务权威，completed 不等待 BOSS，不因后台转存失败回退 failed。
- `material_export_transfers` 的唯一 job_key 与导出一一对应。领取打包时预留 packing；在本地 S3 PUT 前持久化独立 `material-exports/<job_key>` 引用。任何原素材键和其他导出键不在清理权限内，相同字节的两个任务也不会共用物理键。
- 本机 S3 分片创建前记录 pending，收到 UploadId 立即持久化；中断后按原 ID 清理分片。SDK 禁止自动重试创建请求。当前本机 S3 不支持列举 multipart，创建回执丢失且没有 ID 时保留失败占位，须管理员核对该任务私有前缀后处理，不释放配额或盲目重建。
- 打包成功同事务进入传输 queued；打包失败／取消只清理本任务暂存。崩溃时清理推迟到超过打包固定最大期限，迟到子进程无法在删除后再发布。
- 后台 queued/retry → running，每次领取有独立 lease、60 秒续租期限和固定总墙钟。上传与清理使用同一个独立池，默认集群 2 个名额，两个媒体实例各 1；不占打包／生成／剪辑线程。打包提交后唤醒本进程线程，其他实例每 5 秒有界兜底，无第二套 Redis 权威。
- BOSS 目标在首个外部请求前持久化。每次尝试先按完整目标键 Prefix、MaxUploads=2 对账未完成分片；abort 仅作用于该导出。随后 HEAD 和完整 GET 校验可能已成功的目标，complete 回执丢失不会直接触发再上传。
- 分片串行发送，默认每片 64 MiB；1 TiB 上限时自动调整到不超过 112 MiB，分片数不超过 10000。父子进程都有硬截止及父死监护，未知中断先对账，固定对象键同字节重试不会重复生成内容。
- 远端大小及全量 GET 的 SHA256 必须与本地引用相同，ETag 不充当 SHA256。校验失败不切引用、不删本地；上传成功但 SQL 提交失败也保留本地，重试先核验既有远端对象。
- 同事务 `result_ref=BOSS` 和 `verified=1` 后才能删除本地副本，DELETE 后 HEAD 确认不存在。删除失败／回执丢失按原键退避重试，BOSS 下载不受影响。清理阶段租约过期不重新打包或上传。
- 自动尝试默认每阶段 5 次，退避从 30 秒指数增长到一小时；耗尽置 failed 并保留引用及本地副本占位，不丢可下载文件。修复依赖后执行 `scripts/retry_material_export_delivery.py --job-key <原任务标识>`，只重试该 failed 账本，保持原内容和身份。
- 归档任务的持久传输继续收敛；本地副本和失败占位不能因 UI 归档绕过准入。清理后的 local_ref 仍保留审计，但只读存储盘点不再将其算作应存在的对象。升级前使用共享内容键的历史导出不自动转存或删除，保留原引用，避免误伤共享原件。

## 下载及权限

每次下载／签发链接仍校验 owner 和撤销高水位。状态和列表只返回签名 URL、到期时间，不能返回原对象引用或 lease；列表共用一个签名客户端和一次撤销高水位查询。签名到期后前端点击会请求新链接。旧 API 地址保持稳定，302 使用 private,no-store，GET/HEAD 分别签名；HEAD 不下载正文。已有直接签名链接在既定 TTL 内有效，撤销后立即停止签发新链接，不能声称能撤回已经发出的 URL。

下载入口继续走资源预算，状态和历史走控制预算，新提交走 submit 预算。测试客户端由 CookieJar 管理来源范围，不向 BOSS 转发应用 Cookie；签名 URL 不写日志或验证报告。

## SQL 审查

| 查询／副作用 | 访问路径与最坏行数 | 锁与资源边界 |
| --- | --- | --- |
| 全局准入 | 原 active 索引与 transfer retained 索引各至多 queue_limit+1，默认 33，最大 1025 | control 单行串行化；active+retained 不超过同一个队列上限，完成任务不能绕过本地存储占位 |
| 打包领取／本地意图 | job 主键／lease 1 行，transfer job_key 唯一键 1 行 | 打包领取原事务插入 packing；本地 PUT 之前写 ref；事务内无大文件或网络操作 |
| 过期传输回收 | state/is_deleted/lease_until/id 索引 LIMIT 64 | control→一批 transfer；一个批量 UPDATE，不逐行查库；下一次尝试持久退避 |
| 运行数与领取 | state/is_deleted/id 至多集群有效名额+1；ready/next_at/id LIMIT 1 | control 保证跨实例名额；顺序 next_at,id；原 token/未过期/固定 deadline fencing |
| 进度／目标／multipart | transfer 主键 1 行 | 目标只允许首次固定或相同重入；续租 5 秒；保存远端身份不持有外部连接事务 |
| 切引用 | job_key 唯一键 1 行、transfer 主键 1 行 | control→job→transfer；本地 ref、已固定 BOSS ref、lease、期限同时复核，两表原子提交 |
| 删除完成／失败退避 | transfer 主键 1 行 | 外部 DELETE/HEAD 在事务外；完成 CAS fencing；失败不影响用户 completed |
| 列表签名／撤销 | 原 owner 游标至多 51 行；idx_material_revocation_active 逆向 LIMIT 1 | 无 JOIN、COUNT、OFFSET 或逐项查询，签名在 DB 连接释放后执行 |

所有新在线查询都有索引和 LIMIT／唯一键，后台不会扫描完成历史。启动核验表列、唯一索引、索引顺序和生成表达式，缺少迁移或漂移时拒绝启动。

## 配置、容量和发布

新增 `CLUSTER_LIBRARY_EXPORT_UPLOAD_SLOTS=2`、`LIBRARY_EXPORT_UPLOAD_TIMEOUT_SECONDS=3600`、`LIBRARY_EXPORT_UPLOAD_ATTEMPTS=5`、`LIBRARY_EXPORT_UPLOAD_RETRY_SECONDS=30`。API、两个媒体实例沿用统一 BOSS bucket/prefix/public endpoint 和私有凭证，不能配置实例编号或单实例例外。

原 `LIBRARY_EXPORT_QUEUE_LIMIT=32` 同时限制打包活动任务与未释放本地副本。每任务原包默认 20 GiB，打包按源 ZIP、本机 S3 multipart 和成品三份峰值跨进程预留数据盘空间；已保留副本反映在实际磁盘可用量及 SQL 准入中。上传采用固定小块流式读取，默认每槽分片缓冲约 128 MiB，无整包载入内存、无每分片 SQL 查询；上传线程父子最多各一个短 DB 连接，默认增加最多 4 个。不能把该上界或 100000 条数据称为十万用户验证。

发布前查询活跃导出、媒体／导演及外部资源，备份配置／代码／入口，停止全部写者并进入维护屏障。沿用 `scripts/migrate_material_exports.py --backup-dir <私有目录>` 添加新表；旧表与业务字段摘要不变，可重入，完整备份须在空隔离库恢复验证。启动依赖与 Indexer 后恢复业务服务。新前端由 publish_frontend.py 发布到新的不可变目录，再切配置、render、nginx -t、reload，并验证实际资源字节。

回退先停受影响生产者／消费者，保留新表、已固定引用和 BOSS 对象。旧 API 的通用 BOSS 引用仍可下载，但不会提供本轮明确 302／直接链接行为；后台账本保留待修复，不通过恢复旧快照覆盖新任务。运行中的上传先回收本地子进程；未知远端 multipart 等下次按原键对账，不重复打包。

## 验证

新增 19 个 SQL／真实子进程／HTTP 故障 Case，覆盖本地先可下载、同内容独立键、双 Worker 限额、回滚、租约和期限、父进程退出、unknown complete 与 multipart、损坏、取消、清理竞争、签名权限／撤销、重试耗尽、索引与重复迁移。新增 1 个 Chromium 直接链接／过期签名 Case。原 selected/all 两个无 mock Case 增加 BOSS 全量下载摘要、旧入口 302、新链接直达及本地不存在检查。

已合入同期模型生命周期发布；合并后的导出和模型协议交叉回归 60 项通过，单元测试仍为 268 项通过。

开发验收：导出原协议、交付故障和纯协议共 39 项通过；Chromium 导出契约 4 项通过；单元测试 268 项通过。独立隔离 MySQL、本机 S3 真正分片与真实 BOSS 验证使用 73,449,175 字节归档，本机可下载耗时 1.32 秒，完整转存、远端 SHA256、宿主机删除和已打开下载继续完成共 5.69 秒；真实 BOSS 测试对象已按私有身份清理。这是单次功能证据，不是带宽容量承诺。

既有十万到达入口回归在隔离执行器和受控 provider 下通过：100000 请求中 3 个获准、99997 个受控等待，3 个任务完成清理后下一位等待用户进入执行。该证据验证既有准入和持续放行，不代表十万人同时导出或真实云端吞吐认证。交付自身的双 Worker 名额、失败本地保留占位和同内容不同任务清理隔离由真实 SQL 竞争 Case 验证。

全目录结果、发布 commit 和线上 selected/all 下载证据在发布后追加。门控跳过不计为通过，隔离故障注入不冒充真实 BOSS 可用性。

## 普通 HTTP 创建任务修复

实际非 localhost 的 HTTP 页面不提供 crypto.randomUUID，原点击处理因此在发出 POST 前抛错。改用 getRandomValues 生成 128 位随机请求键，保持原幂等重试；初始化异常在弹窗内明确显示并保留选择。新增普通 HTTP Chromium Case，覆盖真实浏览器能力限制、初始化失败提示和相同请求键重试。此补丁只发布静态前端，无数据库迁移或业务进程重启。
