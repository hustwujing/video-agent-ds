# SQL 有界访问整改

本次覆盖素材列表／上传筛选／历史快照、同步状态、SSE 回收、外部请求到期领取、删除队列、素材引用巡检、进度定位、SQLite 缓存和运维审计。原始任务、请求键、素材版本、租约和副作用身份保留。上线结论以文末实际验收记录为准，不能以本设计代替测试证据。

## 查询与并发契约

| 路径 | 访问边界与索引 | 事务、并发与业务语义 |
| --- | --- | --- |
| 素材列表 | `idx_material_{kind_,ready_,kind_ready_}list`，物理 `mtime,id` 倒序，最多页大小 + 1 | 修复展示 `id` 别名参与排序和空筛选重复字典键；沿用 API 读准入及 SQL 连接预算 |
| 上传普通列表 | 账号 `idx_material_upload_actor` 或全局 `idx_material_upload_list`，物理 `ctime,id` | 权限范围不变，先鉴权；不使用业务 attempt_key 作游标尾键 |
| 上传复杂筛选 | 每请求最多 `max(page_size,LIBRARY_UPLOAD_SCAN_ROWS)+1` 候选，默认 257、配置上限 4097；命中后至多一页主键 IN | LIKE 在投影中计算以保持数据库字符比较语义；按已扫描位置继续。空页可继续查找，不自动追完历史，不返回错误的全局零结果 |
| 素材冲突预检 | `uk_material_slug`、`uk_material_entity` 各至多 1 行，有限 UNION | 同时校验两条可能不同的归属；归档身份继续保留原所有者。这是权限软删除规则的明确例外。正式发布仍锁 global release state、两个唯一键并复核 |
| 历史快照 | 主键高水位；每批最多 128 素材；`idx_material_change_snapshot` 每素材一个倒序尾部探测，批量 UNION；版本唯一键 IN | 固定 revision，每批独立短事务，连接释放后等待 50–5000ms，默认 100ms；完整结果仍受 `LIBRARY_MAX_ITEMS` 约束。发布和删除不会改写旧版本 |
| 同步状态 | `idx_material_sync_active(is_deleted,checked_at,id)`，最多 `LIBRARY_SYNC_ACTIVE_SCAN_LIMIT+1` 最近心跳，默认 1025 | 内存过滤和排序这批数据；超限 503，禁止截断后冒充准确总量。Indexer 的活跃数量也沿 idx_material_indexer_active 同上限读取，超限明确拒绝。历史节点页面沿原游标；已知服务无活跃报告时返回 0 |
| SSE 回收 | 三个新增 active scope 索引，每支至多 B 行；最多 3B 候选去重、只处理 B | 原 shard→owner→conversation 配额锁顺序；再按 token 锁连接、复核到期；回收与关闭最多扣减一次。B=`SSE_REAP_BATCH_SIZE`，原准入和实例预算不变 |
| provider/discovery/网关与导演模型到期 | 每状态单个索引队首；provider 至多 3、模型至多 2；按原到期时间和物理主键合并 | UNION 分支 `FOR UPDATE SKIP LOCKED` 最多锁各状态一条；提交仅选中一条，其余锁随事务释放。原 token、期限、迟到回执和不重提协议保持 |
| 模型准入 | 网关 job 未决状态沿 `ix_gateway_job_state` 三次各 1 行；网关和发现模型容量按两个 state 各最多 limit 行 | 保留原 global capacity／media admission 锁；存在未决即拒绝，返回候选最多 2×limit，不扫描已完成历史、不扩大真实容量 |
| 历史与活动读取 | turns/approvals/interactions 明确使用现有活动状态前缀，事件分页使用 ix_event_live | 活跃轮次受账号准入约束、确认受会话 APPROVAL_ACTIVE_LIMIT、卡片受单活动卡不变量约束；允许对有限活跃集排序，避免遍历终态历史。原会话锁、领取与授权条件不变 |
| 索引重建分页 | 新增 `idx_material_search_active_page(is_deleted,id)`，每页沿有效记录读取 | 保持原只读 RR 快照、release checksum 和 leader CAS；完整重建仍是单 leader 受控全量工作，不能把分页当作总量常数 |
| 删除任务 | `idx_conversation_deletion_due` 单状态按 next_at,id；最多 2 条候选 | 跨会话删除没有全局 ID FIFO 业务承诺；每会话仍按 TABLES/last_pk 顺序。采用到期最早优先，每批重新排到队尾，避免大历史会话占据每轮；等待原请求对账的任务按原 next_at 延后。原引用释放锁序不变 |
| 引用巡检 | 原配置 `LIBRARY_USAGE_REPAIR_BATCH_SIZE` 候选硬封顶 128；PK 批读、每版本两个唯一范围存在性探测 | 同一只读 RR 快照，无版本写锁；检查非负以及零值／存在性，只告警，不写计数。不宣称正数的完整精确数量已核对。精确审计、修复须维护屏障 |
| 逐素材进度 | `ix_event_progress_item` 固定 conversation/ref/kind/is_deleted/item 摘要后，seq 倒序取 1；同时复核原 JSON item_id | 事件自身 STORED GENERATED 字段，无第二张可漂移的最新表。仍先锁会话、校验 job lease、状态和取消；事件写入与索引原子提交。SHA256 仅定位，原字符串仍是业务身份 |
| 本地缓存 GC | SQLite `cache_meta.rowid=1` 精确字节数，有限 LRU 候选 | 插入／更新／删除触发器与包状态同事务，缺失／负数阻断；保留 MySQL 精确引用、文件锁、lease 文件身份校验。v1→v2 启动时一次受控重建，正常 GC 不 SUM 历史 |
| 存储盘点 | 所有来源表按物理 PK 固定高水位，每批默认 64、最多 128，批间默认 100ms；SQLite 持久化引用和检查点 | 释放 SQL 连接后等待；归档引用、卡片、导出交付均纳入。结果明确是分时观测，不是全库一致快照，不能授权物理删除；恢复沿已保存水位，重做完整观测须新建检查点文件 |

所有角色继续完全相同配置。未修改 Redis key/Lua、队列容量、账号并发、外部提交或预算结算。有限 UNION 的 SQL 次数固定，不按候选逐条远程查库。新索引增加写入和磁盘成本，不以空库计划证明大规模性能。

## 离线访问例外

`audit_db_projections.audit()` 必须持有有效 `maintenance.offline()` 屏障，CLI 会先要求所有写者停止。全量完整性聚合及相关子查询只保留在这个离线工具，原文件头“已经离线”的注释不再充当保护。逐行检查分批且每条查询释放连接，屏障丢失立即阻止下一批。工具只报告，不自动修复或重放任务。

`shared.maintenance.snapshot/data_fingerprints/restore_into_empty`、已登记的停写迁移、SQLite v1 启动重建属于完整备份／完整性例外；总工作量必然随全部数据增长。不能将覆盖索引或返回 LIMIT 解释成不读取全量，也不能作为 API/Worker 热路径调用。盘点本地 SQLite 的最终差集计数属于只读离线报告计算。

## SQL 审查门禁

`inventory_sql.py` 不再把无 SQL 参数的 Redis pipeline.execute 算成 SQL。`build_final_sql_review.py` 只生成 pending：不猜测索引、不制造通过结论、不清空已有 findings。只有源文件、周边函数、schema 与配置依赖摘要均一致的格式 2 记录才能保留人工审查。

`tests/check_final_sql_review.py` 要求逐条明确审查人、扫描／锁范围、跨服务语义和证据；证据路径必须在仓库内、摘要匹配并说明种类与范围。未解决 finding、过期摘要、无证据和未登记例外均失败。计划验证与并发／容量验证独立说明。旧格式记录不自动升级为通过。

## 部署与回退

1. 在独立工作树完成目标、历史回归和容量检查，提交推送后再同步线上。执行前核对真实在途任务和外部原请求身份，备份节点配置与旧代码。
2. 停止全部 API、导演、媒体、Indexer、网关写者；检查独立 SQL 客户端。使用管理员执行 `python -m scripts.migrate_sql_bounds --backup-dir <数据盘新目录>`；该入口取得本地／集群屏障并备份，新增一个生成列、八个索引，验证所有原业务字段摘要。先在空库恢复备份并核对。
3. STORED 列可能重建 conversation_events：预留表和索引额外空间、评估元数据锁；lock_wait_timeout=5，失败保留备份、原表和停服状态。脚本可重入，第一条 DDL 前拒绝已有不匹配索引／生成表达式；启动校验索引完整形状和生成表达式。
4. 相同角色使用一致的新代码和数值配置；SQLite 是每进程可重建缓存，启动升级与业务权威无关。先恢复依赖、Indexer，再恢复 Worker/API；核对实际进程配置与健康检查。
5. 上传筛选交互使用不可变前端目录发布；更新 ingress root 后 render、nginx -t、reload，验证移动端继续查找、导出创建及真实静态哈希。
6. 回退保留新增生成列和索引，旧代码可继续省略生成列写事件。禁止恢复旧数据库快照覆盖发布后新增事件；若要撤去索引，须再次停写、备份、验证并单独迁移。SQLite v2 触发器应保留或重建该本地派生缓存。

## 验收记录

新增 42 项隔离依赖用例已登记在 `tests/real_machine_cases.json`，分别覆盖有界读取、历史版本、scope 竞争、迁移、缓存和历史规模执行计划。执行结果、实际发布 commit、线上索引与服务、三种 harness、两类导出及十万到达验证在发布后补充；当前本节不声明全部完成。

合入基线推进到 `0da23a4`，保留导演模型请求账本、完整 SSE 终态和沙箱创建子进程超时修复；导演模型到期领取同步采用两个状态索引队首，原 input/lease/request 身份及未知请求期限不变。

素材字段失效沿新增 `idx_material_field_active(item_id,is_deleted,id)` 仅访问当前版本字段。进程缓存状态沿新增 `idx_material_process_active(node,is_deleted,id)` 每轮最多软删 128 条；退出只做一批，死进程目录保留原 node 身份供后续周期继续，清完 SQL 状态后才删除目录。活跃引用与文件租约检查仍先执行，清理失败可继续，无原件删除或业务引用变化。

退休 collection 清理新增 `idx_material_build_retired(state,is_deleted,retired_at,id)`，消除按 ready_at 索引后对全部退休记录排序；保留原 grace、最近保留数量和每轮清理上限。

再次合入 `f2e41db` 的显式拒绝分类与原始上游证据保留。迟到拒绝只结算原 request_key，已 accepted 的任务不被拒绝覆盖，expired/closed 只补证据；这部分使用其他窗口新增用例复验。

部署候选继续合入 `dc0f225`：provider 对账 CLI 环境隔离和错误诊断保留；本轮状态分支到期领取仍在同一函数内，不覆盖该新修复。

提交前完整集合执行：750 项中 688 通过、0 失败、62 跳过、0 未运行。跳过项要求单独启用真实云端或专项环境，不能计为通过。另有 18 项审查门禁、缓存及容量配置单测通过。合入 `0874831` 的沙箱明确拒绝恢复保护和 `b3ce317` 的远端提交部署要求后，集合扩展到 758 项，新增路径单独补测，不将前一轮结果冒充为新增路径已覆盖。

实际十万 HTTP 到达对照见 [脱敏验证记录](db-audit/SQL_VALIDATION_20261215.json)：两侧均 100000 次到达、202=3/503=99997、无传输错误，3 个准入任务和后续补位任务完成，清理后活动标记归零。对照总耗时 65.844→66.686 秒（+1.3%）、API 峰值 RSS 148.8→156.6 MiB（+5.2%）、峰值 FD 132→111。这是共享宿主的单次对照；不能据此认定小幅波动有统计意义，也不能宣称十万付费云任务吞吐已认证。对照覆盖本轮索引／领取／清理变化；后合入的拒绝与诊断路径通过相应故障用例单独验证。

最新合并增量补测：沙箱创建、原分配对账与优先级调度共 69 项通过（106.974 秒）；捕获 286 个实际调用查询变体。原创建 201 后异常、明确 400/401/429、父任务失租、expired_unknown 迟到拒绝、进程退出后恢复和重复创建保护均包含在内。

提交前再合入 `cabea4c`，保留供应商终态错误诊断；完整集合登记变为 761 项。该增量无 DDL、无新增 SQL、无准入配置变化，原始请求身份不变；对账套件单独复验。
