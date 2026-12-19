# 增量索引、内存生命周期与字节预算

适用：API、导演 Worker、素材 Indexer；API、导演及媒体 Worker 的共享检索代码一起更新，配置随所有服务同步。媒体执行、生成供应商、模型选择和前端资源不变。源码基线为 `03b2b83`。

## 全量与增量协议

平时按 `material_release_changes.id` 有界消费增、删、改，不因普通发布新建 collection。默认每 7 天、首次初始化或明确校验损坏时重建全量。

全量开始在同一个 MySQL repeatable-read 快照中读取当前 revision、最大 change id 和完整文档键/版本/摘要。候选构建并校验后，在全局租约行锁及 CAS 下原子更新 active_collection、base_change_id、applied_change_id 和校验摘要；两个游标都初始化为该快照的起点。随后立即调用普通增量流程追构建期间的变化；后续每批确认位置都存在公共 MySQL，而非本地文件。临时 SQLite 只限制快照键的内存，进程死亡可丢弃。

增量批次在一致性快照里读取最多 LIBRARY_INDEX_CHANGE_BATCH_SIZE 条日志和受影响素材的当前投影；同素材多次变化合并为这个快照中的最新状态。先按准确不可变版本写入当前 collection，再按版本边界清旧行。操作全部确认后，以原 token、原 collection、原 applied_change_id 作 CAS 推进公共游标；达到该快照的日志末尾时才推进 applied_revision 和全库摘要。失败/未知不跳游标，接管者从最后确认处幂等重试。base_change_id 和 last_full_rebuild_at 不因增量成功而改变。

Milvus schema v2 的物理主键为 `(doc_key,item_id,item_version)` 的 SHA256，逻辑键仍是原 doc_key。旧 writer 的 upsert 只能触及旧版本行；清理修改后的素材用 `item_version < 新版本`，删除用 `item_version <= 被删版本`。素材删除后重新发布仍递增版本，迟到删除不能命中新版本。检索批查 MySQL 当前 doc_key/item/version/hash，排除删除、旧版本及被移除子文档；有界扫描不足时明确报错，不能返回旧内容。另按 LIBRARY_INDEX_OBSOLETE_SCAN_SECONDS（默认60秒）及素材主键游标有界重扫一批版本清理，收回迟到写入重新带来的旧行；每 7 天全量同时压实派生索引。逻辑摘要对固定 SQL 快照的当前版本校验，不能将暂存旧版本误判为全量损坏。

schema v1→v2 通过一次新 collection 基线完成，无 MySQL DDL、无素材数据迁移。旧物理 collection 切换后先卸载内存，再按回滚期限删除。回退到旧代码必须先停止所有 Indexer；旧版会因 schema 版本变化重新建 v1 基线，不能混跑新旧 writer。

## 不变量与恢复矩阵

| 路径/故障 | 行为与恢复 | 禁止事项 |
| --- | --- | --- |
| 全量索引发布成功 | MySQL 全局租约行先锁定，候选必须仍为 building；原 ready 转 retired。等待两倍查询状态缓存 TTL + 一次查询超时 + 5 秒后 release_collection，确认后标记 unloaded | 不卸载 SQL active_collection，不把远程 alias 当权威 |
| 构建超时、退出、租约丢失 | 新 leader 在全局租约行锁下把未发布 building 转 abandoned；等两倍操作超时后按原物理名字卸载；下一次重建必须等待全部待回收候选完成 | 不在未知提交结果的 finally 中直接删除候选，不持续创建新名字 |
| 卸载 RPC 失败 | 保留原 retired/abandoned 状态，下轮重试相同名字；暂停新建候选，已有 active 仍保留 | 不以回收失败换取更多驻留副本 |
| 迟到 load 回执 | unloaded 集合按 `(retired_at,id)` 稳定游标每轮复查一个，重复幂等 release；进程退出从头恢复游标 | 不把调用方超时等同于服务端绝不会迟到 |
| 物理删除 | 仅 unloaded 且超过原 24 小时保留期；保留原配置的回滚数量，删除前重新校验 active 与租约 | 不删除素材原件、版本、引用或用户数据 |
| 导演 close 超时/异常 | 无条件移除原 lease 的 handoff/owner 强引用；仅保留 sid、lease、generation、锁、路径和名额回调，阻止该原生进程继续接入 | 未确认 close 前不得归还容量；不能杀共享进程影响兄弟会话 |
| close 重试/迟到 stale | supervisor 每轮最多重试一个原身份；closed/stale 或原进程已退出后归还一次名额；新 owner 文件不删除 | 不重放 prompt 或付费工具；未知状态不算关闭成功 |
| 通知消费慢 | 单订阅使用匿名磁盘环形队列，FIFO、消费空间复用、订阅关闭即删除；全局未匹配通知使用同一边界 | 不在共享 RPC reader 上等待消费者腾出内存队列空间 |
| 通知超限/磁盘错误 | 消费者收到显式错误，沿原 Inbox transport 标记结果未确认；单会话清理，其他会话和取消 RPC 仍可处理 | 不静默漏掉完成事件，不自动重发付费动作 |
| 历史/SSE 大消息 | 先按索引查询长度，再取字节预算内的连续前缀；more 根据未取元数据计算；SSE 首屏与发送完的页及时释放 | 不截断 payload，不跳游标，不靠 LIMIT 条数推断内存 |
| 历史单条/上下文超限 | 503 明确告知容量不足，事件保留；主分页允许单条超过页预算但不超过单条上限 | 不能无声丢弃控制卡片或修改历史 |

`material_search_index_builds.state` 已为 VARCHAR(24)，新增 abandoned/unloaded 无需 DDL、数据转换或停写迁移。旧 building/retired 数据由新版 leader 有界接管。先停止全部旧 Indexer 再启动新版，避免旧 cleanup 与新回收并行。每轮每种待回收状态最多读取/处理 16 个，旧积压消化期间不创建新候选。旧版本不识别 unloaded，回退后会停止这类记录的自动清理，不能声称回退同时恢复了旧回收语义。

回滚应先停止全部 Indexer，恢复代码/配置；保持 SQL active 不变。若显式选择历史集合作为 active，必须在维护排除下重新 load、完整校验并原子更新 build 与全局状态，不能只改 alias。正常发布不自动回滚素材 revision。

## 容量与查询边界

- `LIBRARY_INDEX_DESCRIPTOR_BYTES=16777216`：每页最多原配置 500 个键；一次批查 descriptor 长度，按累计 16 MiB 分组再取正文，逐版本解码；Milvus 插入同时受原条数上限与相同字节预算限制。通常一页两次 descriptor SQL，不改成每条两次查询。增量快照按 `(item_id,id)` 和现有 idx_material_search_item 分页，只扫描受影响素材；日志按 idx_material_change_cursor 读取已确认游标之后的有限批次。超大历史 descriptor 明确失败并保留当前索引。
- `DSH_NOTIFICATION_SPOOL_BYTES=67108864`、`DSH_NOTIFICATION_EVENT_BYTES=8388608`：每个订阅/全局队列的磁盘及单事件上限。Python 队列不持有与积压条数成正比的事件对象。文件页缓存仍会计入 cgroup；资源估算须乘同时活跃订阅数（包括短暂 RPC 订阅）和 Harness 数，不能把磁盘队列说成零内存。SDK 在交给本适配器之前仍会解析单条协议消息，这不是 SDK 单帧解析内存上限。
- `EVENT_PAGE_BYTES=4194304`、`EVENT_PAYLOAD_BYTES=16777216`、`EVENT_CONTEXT_BYTES=16777216`：主分页通常最多 4 MiB 原始 JSON，单条特例最多 16 MiB；窗口上下文累计最多 16 MiB。JSON 解码、响应编码和临时副本的倍率另计，并乘 API/SSE 已有准入额度。`ix_event_live(conversation_id,is_deleted,seq)` 支持长度页和选定序号回取；不增加全历史扫描。
- Indexer 回收使用现有 `idx_material_build_retired(state,is_deleted,retired_at,id)`；候选接管与发布均先锁全局租约行，RPC 不持 SQL 连接/事务；每次远程操作后续租，失租不推进发布。
- 同类型服务使用相同默认值及配置。全局并发预算与入口限流保持原协议；未新增按用户常驻任务、订阅或内存队列。

## 验证与发布

真实 MySQL/Milvus 的增删改、删除后重建、迟到旧写、未知写入后接管、构建期间追增量、原子切换与实际卸载由 `tests/run_material_incremental_check.py` 验证，只使用隔离数据库和本次新建 collection。受控故障由 `tests/test_memory_bounds.py` 和隔离 SQL 的 `tests/check_memory_resources.py` 覆盖；队列回归入口为 `tests/run_mysql_queue_checks.py`。真实固定版本 Harness 使用 `tests/check_shared_runtime.py` 的 loopback 模型，不调用付费供应商。历史路由用 `tests/run_pagination_check.py` 的隔离 SQL/HTTP 检查。十万真实 HTTP 到达使用 `tests/run_ultimate_100k.py`，受控执行器与真实云吞吐分别报告；不能将元数据记录数量或配置限额称作十万并发验收。

发布前记录活动任务、原 accepted/unknown 身份、服务快照；备份配置、代码和 Nginx 配置，检查 Nginx。确认远端确切 commit 后部署相同源码；先停止/更新全部 Indexer，再滚动更新导演、媒体 Worker 及 API。无前端变更，不切静态资源目录。发布后检查实际默认配置、服务 PID/健康、原 active 查询可用性、retired 向 unloaded 的推进、抽样 Milvus NotLoad 状态、错误日志和文件 hash。

本次不把仅有空闲内存样本当作生产峰值，不盲设 MemoryMax；原生 SDK 长会话单帧/上下文内存、宿主级 cgroup 预算、真实供应商长时负载仍需独立峰值与浸泡证据。相关限制不是靠本次队列与回收修复即可证明没有 OOM 风险。

### 2026-12-19 Harness 输出管道回查（修复前设计）

追源回归的 design-review-native-inbox.log 曾出现 notification_spool.py 调用原 SDK
close 时的 unclosed file 警告，不能随整体用例成功一并忽略。固定 SDK 0.2.3a3 的
close 关闭 stdin、等待原子进程和读线程，但 stdout/stderr 没有显式关闭；旧 Popen
被释放时才依赖 GC 清理。该发现只证明资源释放不完整，不能据此声称已测到生产 OOM。

宿主按每个 client 安装输出流所有权适配：各读线程在原循环退出的 finally 关闭自己
捕获的原进程管道，避免在仍读取时从另一线程 close 导致阻塞。启动线程之前失败的
残余管道由原 close 完成且原进程退出后回收。保持 SDK 原关闭时限、RPC／错误／
订阅语义，不增加线程、SQL、队列、模型请求或重试，不修改全局 SDK 安装。
正常关闭、进程已退出、读异常、启动中断和重复关闭均应收敛；共享进程中单会话
取消仍只释放该会话，不能关闭同进程其他会话的管道。以真实固定版本原生进程反复
启动／退出的 FD、管道和线程断言，加既有原生追加／并行／取消／崩溃恢复验证。

实现为 dsh-worker/runtime_streams.py，Runtime.start 在启动前安装于当前 client；
常驻 Pool 和原 Runtime 都使用同一入口，通知磁盘队列继续原关闭协议。
runtime-pipes-baseline.log 在真实固定版本原生进程退出后准确复现管道未关闭。
修复后 runtime-pipes-fixed.log 的4个新用例验证读异常、线程启动中断、活跃读线程
不被外部 close，以及四次真实原生启动／退出，FD 均为5、管道均关闭、读线程均退出。
同次15项回归有3项旧内存夹具未初始化本轮新增 memories 字段，补齐并同时验证重型
记忆回调释放后，runtime-pipes-memory-fixture-fixed.log 的3项均通过。

runtime-pipes-shared-native-fixed.log 验证真实4会话同PID、会话交接／取消不影响兄弟、
恢复旧 checkpoint、崩溃后监督重启且不重放请求；runtime-pipes-native-inbox.log 的
7项真实原生／隔离 SQL／受控 HTTP 回归通过（15.962秒，含12会话追加）。这些最终
日志均无 ResourceWarning；故障场景保留既有明确预期错误。首轮夹具缺模型名及过长
Unix socket 路径的日志保留，分别修正为显式本地测试配置与数据盘短临时路径。
没有真实供应商请求；四次 FD 稳定不代替整轮容量、长时内存和线上验收。

### 2026-12-16 发布前验证记录

- 通过：11 项内存边界单测、3 项 Indexer housekeeping、13 项配置检查、35 项隔离 MySQL 队列/资源检查、6 项真实 MySQL/Milvus 增量与切换测试、6 项 Milvus 进程期限测试，以及真实 BM25、Harness 和 SQL/HTTP 历史分页检查。增量测试包含跨批次公共水位、写入后失租、RPC 已执行但回执未知、删除后重建和旧版本物理清理。
- 同条件十万 HTTP 到达：基线与候选均在 6.992 秒窗口产生 100000 次请求，202 为 3，容量外 503 为 99997；容量内 3 个任务完成后，后续 1 个任务成功接入，4 个 Chromium 页面完成验收。API 观测峰值 160.16→155.12 MiB，受控执行器 240.95→225.17 MiB。共享主机单次样本只证明此配置的准入、完成、再准入及无观测退化，不证明真实云端十万视频吞吐或统计显著的内存下降。
- 1000 条约 8 KiB 通知的 Python 堆测量：内存队列保留约 8.45 MB，磁盘队列保留 939 B、峰值 21985 B；计数均为 1000。该测量不包含文件页缓存和 SDK 单帧解析。
- 实际 SQL EXPLAIN：增量日志走 idx_material_change_cursor，增量投影走 idx_material_search_item 且无 filesort，回收走 idx_material_build_retired，旧行扫描走 PRIMARY，事件走 ix_event_live。没有新增 MySQL DDL。
- 初次容量运行因隔离目录缺少 Playwright 解析路径及 Landlock 可见的 .venv 链接失败；修复测试环境后重跑通过。历史分页旧 mock 未接受 include_previews 参数，修正 fixture 后通过。隔离 Milvus 新 alias 首次 describe 的 1600 为预期初始化探测，随后创建并完成断言。失败日志与通过日志均保留在发布机私有验证目录，不提交原始环境或用户数据。
- 未运行：真实付费供应商十万用户长时混合负载、宿主整体 cgroup 峰值/硬限额验收；本次未改变供应商链路，不将受控执行器结果替代这些证据。上线状态由发布后服务、配置、公共游标、实际查询及 NotLoad 检查另行记录。
