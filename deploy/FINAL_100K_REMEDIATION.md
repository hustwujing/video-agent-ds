# 10 万级素材库与任务调度最终改造报告

版本范围补充：本文历史安装入口只完成基础/V4阶段，不证明当前V6运行ready。不得重放新建库ready种子代替升级；当前分阶段规则与原列保护见 [V6历史迁移修复](V6_HISTORICAL_MIGRATION.md)。

本报告对应最终 schema、直接迁移、分布式调度、素材检索、缓存、逐服务状态、全游标 API 和容量验证。项目尚未正式上线，因此删除旧协议和旧迁移入口，不维护双写／双读兼容；现有业务数据、时间字段、历史版本和对象原件必须保留。

## 1. 数据库最终结构与直接迁移

- 所有应用表使用无业务意义的自增聚簇主键，业务 ID 使用独立唯一键，并保留 `is_deleted/ctime/mtime`。
- 只保留 `scripts/migrate_final_protocol.py`。发布时先完整备份源库、恢复到空的新库，再在新库安装最终列、索引、投影和 12 个触发器；源库不改、不删。
- 回填结构化事件引用、turn 根链路、媒体排队绝对 deadline、审批幂等键和 SSE shard 时显式保持旧 `mtime`。
- 迁移前后按旧主键顺序核对所有原列的逐表行数和 SHA-256；DDL 失败保留源库、目标库和备份，不能用事务 rollback 假装撤销 DDL。
- 迁移验证覆盖重复执行、备份恢复、JSON／二进制／微秒时间、12 个触发器、workspace 数量、根链路、媒体队首和 SSE 配额。

## 2. 运行期 SQL 与列表

- 在线代码没有跨业务表 JOIN、`JSON_TABLE` 或 SQL `OFFSET`。
- 656 个 SQL/DDL 单元逐条绑定当前文件及函数哈希，记录预期索引、最坏行数、锁、租约、重试、软删除、外部副作用和分布式契约；0 pending。
- 会话、方案、附件、workspace、目录、预设、素材、文件、历史、上传记录、示例、业务服务、Indexer 和版本引用全部使用稳定游标。
- 附件与 workspace 是两个独立子游标，并各自返回 done 状态；一侧先结束后不会重新读取最后一页。
- `conversation_workspace_files` 取代运行期 JSON 展开；权威 workspace 和分页投影在复制、导演提交、媒体完成及回执修复的原事务同步更新。

## 3. 导演与媒体调度

- 导演继续使用账号／对话两级投影，保存根 turn 和根排队时间；领取、续租、完成和接管同时校验权威与投影 token。
- 媒体新增 `media_job_queue` 队首、`media_owner_queue` 类别队首、`media_owner_usage` 跨生成／剪辑账号额度、`media_queue_usage` 分类运行数和 `media_resource_usage` 沙箱占用。
- 每次领取只看固定 `MEDIA_CLAIM_SCAN_LIMIT` 个队首候选；候选被其他连接锁住时继续 `SKIP LOCKED`，不扫描 10 万任务。
- 同账号生成和剪辑合并计算运行并发；等待上游的 running 任务继续占账号名额；cleanup 沙箱继续占资源名额直到确认回收。
- 媒体心跳在同一事务续 `media_jobs` 和 `media_job_queue`；终态 cleanup 没有调度行，只续权威清理租约。缺失投影 fail closed，不在线创建或清零掩盖漂移。
- 专用 `idx_media_owner_lock(owner_id,is_deleted,id)` 把 10 万媒体任务下完整领取 P95 从 53.318 ms 降到 6.479 ms。

## 4. 素材版本、Milvus 与本地 SQLite

- `material_items` 保存当前投影，`material_item_versions` 保存不可变版本，`material_release_changes` 保存增量水位；全局 revision 不存 10 万素材 JSON 快照。
- 旧对话绑定 X 后继续读取 X；发布 Y 只改变新发现结果。普通软删除不破坏 X，强制撤销由 `material_revocations` 覆盖。
- Milvus BM25 是唯一在线全文召回；两个相同配置的 Indexer 竞争 MySQL 临时租约。每次变更构建新的不可变物理 collection，数量／摘要／样本验证后提交 SQL 指针。
- 业务读取 SQL 指向的物理 collection，不信任迟到旧 leader 改写的 alias；远端 Milvus 调用不持 MySQL 事务。
- 每个业务进程的持久 SQLite 只记录按需包缓存状态，不参与检索。Indexer 基准使用一次性临时 SQLite 限制 Python 内存，结束后删除。
- 原始 ZIP、大图、音频和视频只在任务选中精确版本时下载；缓存命中复核 SHA 和路径。失败 staging 不覆盖 ready 版本。
- GC 同时检查精确 active ref、usage 互斥行、本地 `.lease` 排他锁、TTL／水位和下载状态；只能删本机副本，不能删 MySQL/BOSS 原件。

## 5. 精确引用、计数与删除

- `material_task_refs` 自包含 conversation、任务类型、任务 ID、item/version、active 和释放时间；GC 查询目标版本的 `EXISTS ... LIMIT 1`，不再 JOIN 父任务。
- `material_version_usage` 是快速投影，精确引用表是审计真相。Indexer 以持久 `usage_reconcile_cursor` 每周期核对固定批次；不会把全库引用装进内存。
- 单任务／对话引用数有硬上限；继承、复制、视图挂载、释放和恢复都以 `LIMIT+1` fail closed。
- 删除对话的 API 事务只标记 parent 并创建 `conversation_deletion_jobs`；后台按主键游标每个短事务软删除固定行数，同时释放素材引用，最后删除活动投影。不会锁住整段十万历史。

## 6. SSE 与多 API

- SSE 使用 MySQL 固定期限预留，账号／对话／cluster shard 三种 scope 按固定顺序加锁；Redis 只负责唤醒，不保存唯一额度。
- shard 由随机连接 token 哈希得到，不是实例编号；cluster 总量按 shard 向下均分，未分配余量保留。
- 建连和关闭各一个短事务，不周期续租；正常关闭立即释放，崩溃记录按 `SSE_REAP_BATCH_SIZE` 有界回收。
- A API 建连、B API 处理提交或重连均按 MySQL 事件游标恢复，不要求粘性会话。

## 7. 同类型服务配置与进程身份

- 同类型服务的代码和配置完全相同，不配置实例编号、实例专属阈值或余数所有者。
- 应用不读取 systemd `%i/%N`。`XIAOBAI_SERVICE` 只表示角色；PID、随机 node token、lease／attempt／execution token 只用于短期观测和 fencing。
- 相同角色进程共享角色日志，使用文件锁协调轮转；运行 PID 文件使用短期 supervisor PID。
- 每个业务进程都有独立素材缓存；同机一个或多个进程都不共享逻辑 cache-state。

## 8. 新增和调整的控制参数

| 参数 | 默认值 | 含义 |
| --- | ---: | --- |
| `CONVERSATION_WORKSPACE_MAX_FILES` | 10000 | 单对话权威 workspace 和投影允许的文件数 |
| `CONVERSATION_MATERIAL_REF_LIMIT` | 2000 | 单任务／对话固定的精确素材版本数 |
| `CONVERSATION_DELETE_BATCH_SIZE` | 500 | 分批软删除每个事务处理的行数 |
| `APPROVAL_ACTIVE_LIMIT` | 64 | 当前方案待确认／已确认卡片上限 |
| `MEDIA_CLAIM_SCAN_LIMIT` | 8 | 单次媒体领取最多检查的队首候选数 |
| `SSE_QUOTA_SHARDS` | 8 | SSE cluster 计数固定分片数，不是实例数 |
| `SSE_REAP_BATCH_SIZE` | 200 | 单事务回收的过期 SSE 预留数 |
| `LIBRARY_CACHE_GC_BATCH_SIZE` | 100 | SQLite GC 单轮检查的 LRU 候选数 |
| `LIBRARY_USAGE_REPAIR_BATCH_SIZE` | 100 | Indexer 单周期核对的 usage 行数 |
| `SANDBOX_MAX_UPDATES` | 1000 | 单沙箱任务允许追加并恢复的修改轮次 |

全部参数的单位、合法范围、作用域和启动校验见 `deploy/CONFIGURATION.md`。已删除数字页码参数 `LIST_MAX_PAGE`，因为列表不再接收页码。

## 9. 10 万级隔离实测

同一隔离 MySQL 装载 100000 turns、100000 media jobs／queue rows、100000 素材／搜索文档、100000 SSE 预留和单对话 100000 事件：

| 路径 | P50 | P95 |
| --- | ---: | ---: |
| 导演完整领取 | 5.590 ms | 6.380 ms |
| 媒体完整领取 | 5.311 ms | 6.479 ms |
| 导演账号候选 | 0.297 ms | 0.355 ms |
| 媒体账号候选 | 0.121 ms | 0.148 ms |
| 媒体账号锁行 | 0.201 ms | 0.226 ms |
| 事件第 99000 游标后读取 | 0.920 ms | 1.011 ms |
| 素材深游标读取 | 0.236 ms | 0.278 ms |
| 搜索投影深游标读取 | 0.217 ms | 0.297 ms |
| SSE shard 锁行 | 0.103 ms | 0.125 ms |
| SSE 建连＋关闭 | 6.825 ms | 7.246 ms |

16 路导演竞争在集群额度 16 下领取 16 个不同任务，无重复。完整 EXPLAIN JSON 和原始数据见 `deploy/db-audit/FINAL_PERFORMANCE.json`。这些结果证明当前隔离环境和数据分布下的访问路径，不是生产 SLA；上线仍需观察连接、锁等待、P95、最老 deadline、投影漂移和 Milvus revision lag。

## 10. 最终真机结果

既有基线执行记录为 118 passed、0 failed、0 not_run，脱敏汇总见 `deploy/REAL_MACHINE_VALIDATION.json`。当前 manifest 已扩充为 122 个 Case：原有 61、新增 61；增加孤儿调度投影自愈与无副作用改参重试真机 Case，以及两项显式付费拍摄。未授权运行时付费项记录 skipped，不改写既有 118 条基线结果。

测试中发现的程序错误包括：首次媒体租约过期后仍留在 admission，导致 continuation Worker 无法接管；媒体跨类别账号锁缺少 owner-leading 索引，10 万任务下完整领取 P95 达 53.318 ms。修复后对应失败 Case先通过，再回归 27 个队列 Case、5 个接力 Case和受影响故障 Case；最终媒体领取 P95 为 6.479 ms。

非程序性用户错误复盘补充了 ZIP 重名、符号链接/加密、JSON 文件过大、JSON 语法位置和搜索标识重复的具体定位与修改指导。15 个错误素材 Case及 5 个浏览器 UX Case全部回归通过。
