# SSE 与媒体账号归档投影恢复

本文件描述投影恢复子集；合并发布同时包含供应商删除保护及新增索引，以 [完整发布说明](SOFT_DELETE_LIFECYCLE_REPAIR.md) 的迁移顺序、验证结果和门槛为准。

## 问题及适用边界

API 日志记录到 SSE 准入在 `Limiter.lock_scopes` 抛出 RuntimeError，并向客户端返回 503。此位置对应 `Missing SSE quota scope`。源码中存在可解释该症状的路径：`rebuild_projections` 在停写屏障内软删除旧 SSE 配额，再从仍有权威 reservation 的作用域重建有效配额；没有 reservation 的旧 key 保留为 `is_deleted=1`。其唯一键不含软删除标记，原 `INSERT IGNORE` 遇到旧 key 后不作修改，随后的有效行查询必然失败。线上具体行尚待只读核对，不把这个推断冒充生产数据库证据。

另有导演工具 `run_sandbox_task` 提交失败，异常位于 `media_queue._lock_owner` 的 `Missing media owner usage projection`。同一重建函数会归档没有 queued/running 媒体任务的账号 usage 和类别队列；两条原初始化 SQL 同样使用 `INSERT IGNORE`，会在旧唯一键上留下归档记录，导致新任务无法入队。该异常发生在媒体提交事务内，早于沙箱分配；不能把导演轮次 completed 日志当成媒体任务交付成功，也不能未经权威对账重提原任务。

通用不变量：离线重建后没有活动权威占用的归档投影 key 能再次初始化；有效 key 的计数、队首和运行占用不会因重复初始化而减少。生产行仍未读取，因此保留“代码缺陷明确、生产同源原因待核对”的证据边界。

## 修改与 SQL 审查

`ensure_scope` 保持每次只持有一个业务唯一键的独立短事务，改为原子 upsert。新 key 使用默认零计数；`is_deleted=1` 的归档 key 恢复零计数并转为有效；有效 key 保留原计数。SQL 先计算旧删除标记下的 `active_count`，再更新 `is_deleted`，不能调换赋值顺序。

这个转换仅使用已有离线重建契约：同一事务重新激活所有仍有 reservation 的 key，因此提交后的归档 key 没有 reservation。代码审查确认当前归档写入只在该维护路径；未来不得增加在线归档或在保留 reservation 时标记配额删除。有效计数漂移仍须 fail closed 和权威对账，不允许在线清零。发现线上归档 key 仍有 reservation 时应阻断发布并调查协议违例。

媒体初始化保持与任务入队同事务，依次 upsert 账号全局 usage 和指定类别队列。只对归档记录清除 running/ready 计数、eligible 标记和两个阶段的旧队首；有效记录保留全部状态，公平调度时间 `last_started`、业务键和创建时间不变。然后沿原 usage → 类别行 → 任务投影锁序维护新增任务。离线重建在同一事务恢复所有 queued/running 权威任务涉及的账号和类别；若只读核对发现归档记录仍关联这些活动任务，阻断发布并调查重建契约，不能据归档标记盲目修复漂移。

| 项目 | 影响 |
| --- | --- |
| 权威与投影 | SSE 权威为 `sse_connections`，媒体权威为 `media_jobs`；配额和账号队列仍为派生投影。没有 schema 变化。 |
| 索引与边界 | `uk_sse_quota_scope(namespace,scope_type,scope_key)`、`uk_media_owner_usage(owner_id)`、`uk_media_owner_queue(category,owner_id)`，每条 upsert 最多修改一行。SQL 条数、候选上限、分片上限和连接预算不增加。 |
| 锁序 | SSE 初始化单键事务结束后进入 `shard → owner → conversation → reservation`；媒体保持全局 owner usage 在类别行之前，同账号串行，类别锁最多两行。release/reap/finish/recovery 顺序不变。upsert 的排他锁开销需要真实并发基线验证。 |
| 配额与身份 | 集群、账号、对话、本地限额不变；token、namespace、固定 TTL、超时、取消、迟到释放不变。 |
| Redis | 无新增或变更操作，不作权威回源或失效修复。 |
| 副作用 | 不提交导演任务、供应商请求或付费任务，不新增数据库重试。 |
| 用户结果 | 归档空闲 key 能重新建立实时连接及受理媒体任务；真实容量满的拒绝、运行中的跨类别限额和重复请求去重继续生效。 |
| 容量目标 | 保持十万到达场景的现有入口拦截和资源上界；尚无本候选同负载实测，不声明容量认证。 |

## 回归与发布门槛

扩展现有 `FinalProtocol.test_sse_shards_are_internal_and_cross_limiter_quota_is_global`：真实隔离 MySQL 先持有及释放 reservation，再调用生产离线重建；分别覆盖归档零计数和历史非零计数，两独立连接同时初始化与准入，仅一条连接通过账号限额；重复初始化保留活动计数，重复释放后权威 reservation 与有效投影均为零。现有 manifest 的 `RM-FINAL` selector 不变，不新增或伪造通过 Case。

扩展现有 MediaClaim 三个 selector：提交与去重覆盖新账号、实际离线重建归档的零／历史非零记录、初始化事务回滚，以及旧队首和标记清理；跨类别用例在 generation 仍运行时恢复 editing，断言全局 running 保持 1 并继续阻止新领取；并发用例在五个归档账号上用十个独立 SQL 调用入队，再验证账号与沙箱并发上限。以上用例已写入候选，尚未执行，不把语法通过算作真实 MySQL 通过。

| 服务 | 调用与发布影响 |
| --- | --- |
| API | SSE 建连；Studio 媒体提交、取消及状态查询。需要回归并滚动部署。 |
| DSH worker | 工具提交通过 `shared.media.submit` 入队，直接涉及原故障。所有同类型实例回归并滚动部署。 |
| editing / generation worker | 消费 `media_owner_queue` 和全局 owner usage，涉及领取、暂停、接管、完成及清理。代码同步后按原租约退出协议滚动部署并核对在途身份。 |
| Indexer / model gateway / Nginx | 不调用变更初始化路径；静态文件和实际健康核对，不为本候选重启无关服务。 |

发布前必须完成：

1. 对原故障作用域、固定分片、媒体账号／类别作有界只读核对，确认归档行及对应 reservation、queued/running 任务的实际状态；继续记录所有在途 turn、media、provider attempt 和 cleanup。
2. 在指定 Git 工作目录应用候选补丁，核对差异和逐条 SQL 清单。候选已同步三个审计文件的文件／函数 hash 与 SQL key；投影子集原为 724 条目录，完整候选扩展后的逐条数量与状态以 FINAL_SQL_REVIEW_SUMMARY.json 为准。审计证据明确写为未执行真实 MySQL/EXPLAIN/并发/容量；须补充本次真实结果后发布，不套用历史通过数量。
3. 在受控隔离 MySQL 执行上述原 selector、完整 `check_remaining_db_risks.py` 与 `run_mysql_queue_checks.py`，以及 SSE 多实例、过期、迟到释放、断连、媒体取消／失败／恢复及容量回归；对照原版本进行同负载并发验证。按发布规范执行全部非付费门槛并单独安排独占 Case。只有未调用外部执行的任务入队和领取允许在这些测试中构造，不发起付费任务。
4. 备份配置与当前代码，检查 Nginx。本子集不新增 DDL，但本次合并发布包含供应商索引，必须执行完整发布说明中的停写、维护屏障、窄范围迁移与恢复演练，禁止把整包直接滚动上线。提交、推送并核对远端 SHA 后，使用 `scripts/sync_local_deployment.py` 同步确切提交，按上表滚动部署受影响服务；同类型实例全部使用一致代码配置。
5. 线上验证 SSE 建连、游标恢复、释放和投影，以及媒体受理与原故障任务的权威状态；按任务逐项验证部署期间的租约、checkpoint、外部 task ID、产物与 cleanup。不得取消或重提在途任务。

回滚恢复受影响服务的旧代码和原部署配置，不删除 reservation 或媒体任务、不重置配额和队列；旧代码可能再次拒绝尚未恢复的归档 key，须在回滚报告中保留此限制。

## 初始审查记录（真实执行前）

- 已有：异常位置与 HTTP 状态的脱敏日志、schema 唯一键及重建/初始化/领取/释放/回收源码审查。
- 待核对：生产数据库作用域行及 reservation。
- 已通过静态项：4 个候选 Python 文件语法、补丁应用检查、SQL 清单源码一致性、编码规范链接；均不代表真实数据库/业务通过。
- 基线 manifest 原先预期 185 条、实际生成 187 条。完整候选已补齐两个遗漏锁序 selector 并新增 8 条 provider 删除回归，总计 195；已有 185 个 ID/selector 保持不变。目录一致性通过不代表真机执行通过。
- 待执行：真实 MySQL 回归、并发性能、非付费发布检查、Git 提交推送、滚动部署及线上验收。
- 执行环境阻塞：数据库 socket 和 systemd 访问被拒绝，指定 Git 工作目录不在可写范围。候选文件独立保存在私有数据目录，生产源文件未修改。

以上未执行及权限阻塞记录属于重启前审查阶段。2026-12-12 后续会话已完成真实行核对、隔离 MySQL 与恢复回归，最终结果以 [完整发布说明](SOFT_DELETE_LIFECYCLE_REPAIR.md#2026-12-12-发布验证) 为准。
