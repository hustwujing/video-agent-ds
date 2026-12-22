# 3. 数据库与数据访问

## 最终建表规范

新业务表以及被重建的最终表必须满足：

- `id BIGINT NOT NULL AUTO_INCREMENT` 作为无业务意义的 InnoDB 聚簇主键。
- 业务标识使用独立列和 `UNIQUE KEY`，不得把可变业务语义绑进聚簇主键。
- 业务数据包含 `is_deleted TINYINT(1) NOT NULL DEFAULT 0`、`ctime DATETIME(6)`、`mtime DATETIME(6) ... ON UPDATE`。
- 列、表、关键索引必须有能说明语义的 COMMENT；字符集统一 `utf8mb4`，当前新表使用 `utf8mb4_0900_ai_ci`。
- 所有列表索引最终以稳定唯一列（通常 `id`）收尾，避免同时间戳漏项或重复。
- 业务唯一键不依赖软删除的 NULL 巧合；明确设计“删除后是否允许复用同一业务键”。

`shared/schema.sql` 与 `shared/material_schema.sql` 的全部应用表均执行此规范：`turns.sequence_id` 作为既有无业务意义自增聚簇键，其余旧核心表使用 `pk_id` 或 `id`，原业务键保留唯一索引。`scripts/migrate_final_protocol.py` 只在停写维护屏障内对新数据库副本直接迁移，并按旧主键顺序核对原列摘要；禁止在线随手改表。

### 离线迁移的历史定义

升级前及重入时按完整表定义核对。只有从固定、已演练的历史变更生成的明确预期可以
作为另一种已知结构。不得统一删除 COMMENT、忽略列属性或对索引内部列排序后接受漂移。
已有审批与索引构建表的确切差异见[历史结构核验](../../deploy/SOURCE_TODOS_MIGRATION.md#已有审批与索引构建表的精确匹配)。

## 删除规范

- 对话删除前及后台每批清理前，必须检查原供应商请求是否仍为 submitting/accepted/unknown；历史归档未决记录也阻断清理。使用 `ix_provider_conversation_state(conversation_id,state,pk_id)` 覆盖索引，不扫描终态历史；不得先释放仍需对账的素材引用。已排队/正在 finalizing 的旧删除任务也必须执行保护，等待沿用 `QUEUE_RETRY_SECONDS`。
- `provider_attempts.is_deleted` 只控制业务可见性，不返还未结外部在途量或一分钟内已发生的提交额度；迟到受理回执按不可变 job/request_key 保存到原行，包括归档行，不恢复父对话/任务/引用。历史已删除上下文不在线猜测恢复，须按原请求对账。
- 未确认期限写入原 `provider_attempts.unconfirmed_until`，后台按 `ix_provider_reconcile` 有界领取、提交 token 后事务外查询；按原 PK/token 落账。到期查不到按已授权政策转 `expired_unknown`，只释放本地占位，原身份/远端未知结果保留；`review_at/review_reason` 与释放同事务写入，异常浏览按 `ix_provider_review` 键集每页最多 100 条。模型原请求按 `idx_discovery_expiry` 每次回收 1 条，不退款或重开父任务。迁移只新增列并保持全部旧列摘要，详见[原请求对账](../../deploy/EXTERNAL_RECONCILIATION.md)。
- 人工授权关闭历史未知请求使用独立 `closed_unknown` 状态；它保留副作用未知语义和原行审计摘要，解除在途占位但不抹除一分钟提交历史。只允许停写备份后按准确清单转换，禁止把普通软删除解释为释放外部任务。部署及逐条 SQL 审查见[人工关闭流程](../../deploy/PROVIDER_UNKNOWN_CLOSURE.md)。
- 用户素材、版本、上传历史、业务投影默认软删除，并保留上传者、时间、版本和审计信息。
- 权限校验查询必须显式包含 `is_deleted=0`，不得依赖调用者过滤。
- 短期登录会话、过期上传票据、临时租约、派生缓存和可重建测试数据允许有界硬删除。
- 硬删除必须写清数据为何可重建、上限、索引和失败恢复；不得在用户请求路径无界清历史。
- BOSS 原件、历史素材版本和仍被引用版本不能因 UI 删除立即物理删除。强制下架使用独立 revocation 语义。

## 最小查表原则

- 所有新增、修改及源项目迁移的数据库访问都必须按“最少必要查表、优先索引定位、有界读取”设计：尽量减少访问表数、SQL 往返、扫描行数、回表次数和返回字段；比较整个业务操作及其并发放大成本，不能只看单条 SQL 长度或数量。
- 尽量避免连表；运行路径继续禁止跨业务表 JOIN，优先单表按主键、业务唯一键或合适的复合索引定位，确需其他表的数据时只按有界 ID 批读。不得为拆 JOIN 引入 N+1、逐行存在性检查或全表搬到应用内关联。
- 过滤、排序、分页和队首／到期探测必须核对索引前缀及实际访问路径；可用索引端点、覆盖索引或已有事务投影满足的读取，不扫描整段历史再聚合。仅有索引、FORCE INDEX 或 LIMIT 不能证明少扫描，必须结合执行计划、实际扫描行数和数据分布验证；不得为追求覆盖索引盲目扩大索引和写放大。
- 同一操作中重复读取同一事实应尽量合并或复用已验证结果；不得省略鉴权、事务原子性、锁顺序、租约 fencing 或远程操作后的版本／CAS 复核。减少查表不能用过期缓存替代权威，也不能通过拆事务改变一致性。
- 确有必要的额外查表、索引不可用或离线全量核验必须记录原因、替代方案、规模／时间上限和测量证据；离线例外不放宽线上查询红线。

## 查询形状

- 参数一律使用驱动占位符；表名、列名、排序字段只能来自代码白名单。
- 运行路径禁止跨业务表 JOIN。先按索引从一张表取有界 ID，再批量读取并在应用内组装。
- 禁止 N+1/循环查库。使用有上限的 `IN` 批次或 `executemany`，批大小必须配置或在代码中有明确常量和最坏说明。
- 禁止无界 `SELECT *`、无界 COUNT/SUM/MAX 和为了分页先加载全量。准入、首页和状态类热点使用事务投影或预计算游标。
- `conversation_workspace_files` 是权威 workspace JSON 的分页投影；写事务必须同时更新两者。运行路径禁止用 `JSON_TABLE` 或 JSON path 扫描代替可索引明细。
- 新高基数列表使用 keyset cursor。兼容页码/offset 只能用于有硬页数、页大小和数据规模上限的路径。
- `LIMIT size+1` 生成 `has_more`；没有业务必要时不计算精确 total。

## 索引 Review

每条新增或改写 SQL 必须说明：

1. 预期使用哪个索引，以及过滤、排序、范围与索引前缀如何对应。
2. 最坏用户/对话/任务/时间窗口会检查多少行；不能只写平均值。
3. 同时可能运行多少份，会占用多少连接、CPU 和 buffer。
4. 是否锁行、锁几行、锁顺序是什么，是否包含热点全局行。
5. 空库 EXPLAIN、隔离规模数据实测和真实线上分布分别证明了什么，不能混为一谈。

索引命名沿用 `uk_`（唯一）和 `idx_/ix_`（普通）。覆盖索引不是免费优化；必须评估写放大、存储和 DDL 元数据锁。

## 事务与锁

- 事务只包含数据库读写和有限应用计算；禁止模型、HTTP、BOSS、Milvus、文件复制、解压、sleep。
- 先锁权威父行，再锁任务/投影/计数行；同一协议所有路径必须使用相同顺序。
- 状态改变与事件、引用释放、配额投影必须在同一事务完成。
- `FOR UPDATE SKIP LOCKED` 用于领取竞争，不用于绕过必须串行的账号/全局计数锁。
- 事务外远程校验后，回到事务内必须重新读取并比较 ticket/版本/CAS 条件，防止 TOCTOU。
- 捕获异常必须回滚；事务提交后才发布 Redis 唤醒。
- INSERT 必须显式列名，禁止 `INSERT ... VALUES` 依赖表列顺序。
- 账号、会话、事件、资产和上传票据的运行写入已显式列名；以后新增调用也必须遵守。临时凭证清理必须后台分批，不能在登录事务全量删除。

## 投影与触发器

- 热点 COUNT 可以改成投影，但投影必须与权威状态在同一事务更新并有对账工具。
- 使用触发器维护队列计数时，插入、状态更新、owner/category 变化、删除和回滚必须全部覆盖；触发器写锁顺序要固定。
- 请求路径直接读到负数等不可用计数仍保留原保护，不能悄悄 `GREATEST(0, ...)`。准入后台审计是用户明确要求的报告例外：只记 ERROR，不写／读取类别阻断标记，不自动修复；其他配额协议不因此放宽。
- 投影修复必须离线或使用严格 fencing；禁止在高并发请求里全表校准。
- SSE 离线重建会软删除没有权威 reservation 的旧配额 key；其归档计数不再代表当前占用。准入允许在独立单键事务中将该 `is_deleted=1` key 原子恢复为 `active_count=0,is_deleted=0`，必须保持所有 `is_deleted=0` key 的已有计数，不能把此生命周期转换用于修复有效投影漂移。
- 媒体账号全局 usage 和类别队列只会在离线重建时归档没有 queued/running 权威任务的 key；再次入队时允许原子恢复该空闲 key 的零计数、空队首和不可领取标记，并与新任务入队同事务提交。有效账号／类别的状态与运行占用必须保留；原公平调度时间、业务唯一键和创建时间不变。归档范围与权威不符时必须停止恢复并对账，不得在线扫描或重置有效投影。

## 分页与批处理

- 列表接口统一返回 `items/page/page_size/has_more/next_page`，高基数接口增加稳定 cursor。
- 批处理使用自增主键或稳定复合游标向前推进；每批提交/续租/记录进度，不能 OFFSET 扫描不断增长的表。
- 批处理必须可重入，写入使用唯一键或 CAS，失败后不会重复计数。
- 删除/清理按有索引顺序 `LIMIT` 小批执行，不在一次事务删除整段历史。

## DDL 与迁移

- 项目尚未正式上线不等于可以丢数据。允许直接迁移最终结构，但必须先停全部写服务、获取 `shared.maintenance.offline()` 本机锁与 MySQL 集群维护屏障并生成校验备份。
- 迁移前检查所有 queued/running、有效租约和外部在途任务；不能只看某个 Worker 是否停止。
- DDL 前核验触发器及 binlog 要求的管理权限；迁移账号与运行账号分离，不通过放宽 `log_bin_trust_function_creators` 等全局设置绕过权限。
- DDL 会隐式提交，不能宣称后续 DML rollback 能撤销 RENAME/ALTER。
- 迁移脚本必须验证源/目标行数、摘要、唯一性、引用、索引和触发器；失败保留备份及归档，不自动删源表。
- 恢复演练只能写入空测试库，校验每表行数和备份 SHA-256。
- 同时核对迁移前后原业务字段摘要；对明确允许变化的租约／派生控制字段列出例外，不能把所有差异一概忽略。导出只跳过真正的 STORED/VIRTUAL GENERATED 列，必须保留默认生成的创建／修改时间。
- 完整备份、索引、12 个触发器及最终投影安装入口见 `scripts/migrate_final_protocol.py`。导演、媒体、活动、workspace 与 SSE 投影必须从权威表核对；已有数据不能仅凭非空就宣布迁移完成。
- 大表 DDL 必须评估锁、磁盘翻倍、复制延迟和回退；正式环境需要数据库 owner/DBA 决策。

## Redis 与跨存储契约

- Redis 的键空间、用途、owner／会话作用域、Cluster hash tag、值 schema、TTL、失效触发、读写者、原子操作、失败返回和重建路径必须明确；不能临时新建第二套任务权威或配额真相。
- 修改 Redis key、Lua、TTL、缓存失效、连接池或重连策略，必须逐操作检查所有生产者／消费者。涉及多键原子操作时验证 Cluster 同 slot 与脚本有界；禁止在线 `KEYS`、无界集合遍历和大 key 全量读取。
- 缓存不能授权任务、改变素材精确版本或覆盖更新后的 SQL 状态；填充前后的版本／失效竞争必须受控。过期、淘汰和冷启动需要有界回源、并发合并、退避／抖动与总量限制，不能随十万用户线性放大数据库压力。
- activity 冷读在一个只读 REPEATABLE READ 事务中读取 owner／事件游标和活动投影，每项唯一键最多一行；一次请求最多一次快照读取，SSE 最小游标校验共用此预算。并发提交只禁止旧快照写缓存，不能把已成功的一致读取改为 503，也不能为填缓存循环重查。发布 Lua 同时校验版本和原锁 token；锁竞争仍受控拒绝，Redis 故障不得无界回源。
- 已完成 SQL 读取后的缓存写入／解锁故障只记录原因，不能覆盖读取结果或原 owner/SQL 异常；未取得缓存协调许可或版本时仍拒绝，不能在 Redis 故障下全量回源。解锁失败由原有限 TTL 回收，不追加忙等或后台线程。
- 短期协调锁必须有 token、有限 TTL 和原持有者释放条件；过期持有者不得继续写权威状态。Redis 不可用或协调结果未知时，按现有接口语义拒绝／退避，不能无条件放行或把每条连接切成高频 SQL 查询。
- Redis 通知仍在 SQL commit 后发送。通知丢失、重复、乱序、Redis 重启或重连不能丢已受理任务；按 SQL 状态与游标恢复，且恢复扫描和唤醒扇出有界。
- SQL／Redis 任何变化都要同时检查并发、租约、流程推进、查询／缓存性能、业务和数据保留；受影响 SQL 必须逐条连同附近逻辑复核，不能仅凭迁移成功或单条 EXPLAIN 通过。

## 优先消息的存储例外边界

- 活跃导演 inbox 跨来源按 ix_turn_active(conversation_id,status,is_deleted,sequence_id) 顺序领取一条或读取最多 QUEUE_OWNER_LIMIT+1 条运行输入。过滤范围仅限同会话同状态的活动行，禁止扫描历史。保留 ix_turn_inbox 的单来源查询能力。新增索引由 `scripts/migrate_director_inbox.py` 停全部写者、完整备份、摘要验证后安装，启动门检查完整索引形状。追加使用既有 origin_turn_id/native_message_id，不复制正文、不改幂等 payload。
- 追加终态的 start 时钟一次有界 IN 批读；每条消息的事件序号和既有素材引用释放在父终态事务内完成。此处保留最多 `QUEUE_OWNER_LIMIT` 次独立终态写入／引用释放作为受控事务例外，禁止扩展为历史查询或按空闲会话轮询。当前部署上限为 10 条输入／账号、12 个执行租约；最坏查询、锁、100 条上限实测与容量对照见[会话追加报告](../../deploy/DIRECTOR_SESSION_APPEND.md)。

- 优先级 Redis hint 在入队前只读；缓存不存在不回源、不填充，不在事务中查活动任务判级。账号定时刷新和注册／等级更新事件是独立生产路径。
- `turns.queue_class` 固定原始判定；会话／账号类别投影与既有队列状态同事务维护，使用单表复合索引，不增加正文副本、JOIN 或两套 running 计数。
- `priority_cache` 所有写入在 SQL 连接释放后执行，各任务 flag、关闭版本和会话索引同 Cluster slot；任务结束仅清自身。缓存故障不得回滚已提交任务，也不得释放 SQL 额度。
- 优先结构迁移只在停写备份副本执行，保留全部旧列及审计时间；每批最多 500 行，批量读取和应用内合并，重复运行按现有高优消息重建新增投影。详见[优先级契约](../../deploy/PRIORITY_MESSAGE_DESIGN.md)。

## Agent 设置版本

TODOs 设置写入使用 `账号→会话（仅会话设置）→角色策略/设置/Profile版本→原回执`
锁序；正文传输必须在事务外，提交重验 CAS。个人 Profile 仅追加，归档仍占保留版本额度；
会话删除仅分页归档会话设置和对应回执，不删除个人正文。新建任务解析后的设置必须冻结，
恢复不得重新选择模型或 Profile。离线结构、查询边界及当前验证状态见
[TODOs 迁移契约](../../deploy/SOURCE_TODOS_MIGRATION.md)。

分镜创建在预检、预留两个事务中各自读取最新分镜和视频策略及会话设置。单事务内
模型准入与选择共用同一次策略读取，不得跨事务缓存。续写保留原设置并复核模型可用性。
已落地 Take 仅对本 job、当前媒体类型及目标的三个原请求键批查已受理任务。未落地的
完成回执仍须按原请求收集。详见 [SQL 核查](../../deploy/V6_SQL_REVIEW.md)。

## SQLite

- SQLite 仅用于每进程缓存状态，数据库位于数据盘，启用 quick/integrity check。
- SQLite 损坏时隔离并重建，不回写 MySQL 权威元数据。
- 多线程访问使用短连接/事务和文件锁；不能把 SQLite 当跨实例协调器。

证据入口：[数据库审计](../../deploy/DB_STANDARDIZATION_AUDIT.md)、[JOIN 审计](../../deploy/DB_JOIN_AUDIT.md)、[分页](../../deploy/PAGINATION.md)。

## V4 队列对账边界

准入对账由独立后台线程调度，SQL singleton 租约和同一连接 GET_LOCK 双重协调；一个有效结果发布者且实际快照不重叠。每次只核查一个类别，任务统计和计数器都在同一 REPEATABLE READ 只读一致性快照内，类别之间释放事务和连接。每类最多读取 100001 条活动权威（含越界探针）、100002 条非零计数；新增 audit_category 生成列把非法类别归入 invalid，通过 idx_queue_admission_audit(audit_category,active_count,category,owner_id) 过滤，不读历史零计数。超限数字只作下界、结果 incomplete，不报告通过或漂移；每条 SELECT 默认 2 秒。差异、超时、连接失败只记含原因、数字和最多十条差异的 ERROR，既有 queue_corrupt 标记保留但不再用于准入。正常账号／全局容量和请求内负数保护仍生效，计数漂移仍可能造成容量误判；不自动修改计数。调度结果只在原 token 和未过期租约下提交，异常与素材索引状态隔离。详见[准入报告式对账](../../deploy/ADMISSION_AUDIT.md)。

V4 卡片分页固定使用 idx_interaction_page(conversation_id,is_deleted,id)，避免优化器在集中历史数据上选择跨会话主键倒扫；列表保持稳定主键游标与服务端最多 21 行（含翻页探针）。


V4 启动触发器校验：运行账号不授予 TRIGGER/DDL 权限。离线迁移创建无参数只读 definer 过程 runtime_protocol_triggers，仅对既有运行账号授予该过程 EXECUTE；固定查询本过程所属数据库的六个协议触发器，最多七行，不接受动态 SQL 或任意数据库名。备份保留过程原 DDL/definer，空库恢复重建同一过程并验证其读取目标库，禁止读取源库冒充恢复成功；不同目标库的最小 EXECUTE 授权由恢复操作显式完成。遇到其他未支持的视图/过程必须阻断备份，不得忽略。

素材导出新增 `material_export_control` 和 `material_export_jobs`，停写后加表并为撤销记录添加活动游标／素材活动复合索引；原业务行与字段摘要必须不变。活动索引／账号唯一约束由 STORED GENERATED 列驱动，无独立计数投影。全库历史快照按 LIBRARY_EXPORT_BATCH_SIZE 逐页读取主键（默认 64、范围 1–128），使用一次 UNION ALL 批量组合每素材一条索引尾部 LIMIT 1 变更查询，再批量读取准确版本的有限字段；不 JOIN、不取整个 descriptor、不持长一致性事务。两批间按 LIBRARY_EXPORT_BATCH_PAUSE_MS 强制停顿（默认 500、范围 100–5000 毫秒），等待时必须释放事务和连接。导出队列的全局控制行是有界小队列的显式串行化例外，最坏读 1025 个活动 ID，不扫描已完成历史。索引、锁顺序和最坏行数见[逐条 SQL 审查](../../deploy/MATERIAL_EXPORTS.md#sql-与跨服务审查)。
沙箱未决清理继续使用 sandbox_allocation_attempts：新增 cleanup_receipt、cleanup_token、unconfirmed_until、review_at/review_reason，后台 ix_allocation_cleanup(state,next_cleanup_at,id) 取 1 行，唯一 job/attempt 短锁领取后释放事务，再执行远程控制；回执按原主键与 token 围栏。审计列表 ix_allocation_review(review_at,id) 固定截止时间与键集，最多 101 行。父任务 cleanup→done、原资源投影减一和清理事件仍在原会话→任务事务提交，不能因本地释放改成功业务结果。离线迁移只回填新列，保持全部旧列包括 mtime。

模型网关新增 model_gateway_capacity/model_gateway_requests；全局准入锁→原 job→原请求，完成结算一次；到期只锁原记录且不退预算。索引、离线 DDL 校验和历史保护见[模型生命周期](../../deploy/MODEL_REQUEST_LIFECYCLE.md)。

导出两阶段交付使用 `material_export_transfers`：打包前预留唯一 job_key，外部写入前保存独立 local_ref／boss_ref／multipart 身份。`ready/retained` 为 STORED GENERATED 列，分别索引到期领取与保留本地副本；历史行不会参与在线扫描。大小及全量远端 SHA256 校验后，同事务切换任务引用并安排清理。锁顺序 control→export job→transfer；领取过期回收每批 64、队列上界 1025、签名列表按整页共用一次撤销高水位读取，禁止逐行回源。详见[交付 SQL 审查](../../deploy/MATERIAL_EXPORT_DELIVERY.md#sql-审查)。

SQL 有界整改：列表 ORDER BY 必须明确物理表主键，不能与展示 `id` 别名冲突；复杂上传筛选须固定候选预算并返回扫描游标。多状态到期领取分别沿单状态索引取头、有限合并，不能将最终 LIMIT 当作排序前扫描上限。SSE scope 回收候选最多 3B、实际最多 B，配额锁序及到期复核不变。逐素材进度通过事件生成列／索引定位，事件事务与 lease fence 不变。完整设计、扫描预算、写放大、离线例外和迁移入口见 [SQL 有界整改](../../deploy/SQL_BOUNDED_REMEDIATION.md)。全量投影审计必须真实持有维护屏障；在线引用巡检只读报告，不用旧快照覆盖新引用计数。

历史消息窗口沿 `ix_event_live` 的 conversation/is_deleted/seq 前缀分页；活跃轮次、确认和卡片分别固定使用 `ix_turn_active`、`ix_approval_conv`、`idx_interaction_active`。不能让优化器退化为仅按会话读取全部终态历史。跨状态排序只作用于原账号准入、确认上限或单活动卡不变量限制的活跃集合，锁顺序和额度不改变。

准入对话核查的 status/source 多 IN 组合不得仅凭 FORCE INDEX 声称有界：已验证优化器会选择全覆盖索引扫描。使用固定十个精确前缀 UNION ALL、整个合并统一 LIMIT 后聚合；规模 EXPLAIN ANALYZE 必须证明叶子不读取 completed 历史。

准入队首探测可把固定五个 source 的精确索引 MIN 端点合为一次 UNION ALL，不得变成 IN 范围全量聚合。必须比较实际扫描、服务端语句时间和原类别锁持有时间。导出空轮询可在原事务内无锁探测 ready／queued 和过期租约各至多 1 行；无结果只返回，有结果必须取得原 global 锁并以 READ COMMITTED 重新检查全部容量和租约，禁止用预探测授权写入或缓存空队列。设计及验证见[SQL 往返优化](../../deploy/SQL_ROUNDTRIPS.md)。

容量探测可对原索引、原 LIMIT 内层结果做 COUNT，只返回一个标量；不得将 LIMIT 放在 COUNT 外层。有限状态 UNION 必须保留每支边界，供应商检查顺序、归档未决占位和速率窗口不得变化。须分别实测空集、默认／大额度、满额与多连接竞争：减少传输不等于减少扫描，派生表的服务端成本必须报告。见[任务调度 SQL 优化](../../deploy/SQL_SCHEDULING_COUNTS.md)。

无锁存在性探测还须覆盖“删除了大量历史行、旧快照仍保留版本”的计划。仅返回常量的覆盖索引探测可能选整段索引扫描；本项目调度探测投影非覆盖列并只消费标记，在该场景验证范围计划。`FORCE INDEX` 和 `LIMIT 1` 本身不构成有界扫描证明。

搜索参考选择必须以 `research_selection_groups/candidates` 保存准确原job/modality及token，不以名称或进程集合授权。提交搜索在原会话父锁、既有全媒体单在途检查后查询pending预算（≤126预留最多2组）；完成结果、原job终态、选择投影及接续同事务。128只限制当前pending，已选择/跳过/替换历史保留但不永久占预算。点击/刷新沿原owner、gate revision、lease锁序；plan在CLI前与发布事务内复查，batch无来源角色检查整个阶段最多一次SQL，不逐项查询。旧数据必须停写备份后准确回填，旧待用卡失效、歧义保持未授权，新服务缺协议ready拒绝启动；两表沿原分页删除协议软归档。查询索引、1601候选保护行、128组预算证明、故障与恢复矩阵见[搜索参考选择围栏](../../deploy/V6_RESEARCH_SELECTION.md)。

V6 研究候选在线批查固定 `idx_research_candidate_token`，最多 64 个准确引用、128 个待选组及每组 12 个候选；已不可用历史不能进入匹配范围。两张研究表的软删除分页固定各自 `(conversation_id,is_deleted,id)` page 索引，避免优化器按其他 cid 前缀扫描保留历史。参考分析完成/排队取消复用已锁定原任务 payload.ref_id，以 `(conversation_id,ref_id)` 唯一键并保留原 analysis_job_id 围栏更新；附件解析不写候选。实际 EXPLAIN/ANALYZE、迟到回执与取消测试见 [V6 研究 SQL 边界](../../deploy/V6_RESEARCH_SQL_BOUNDS.md)。


删除页面的批量 PK 更新，以及 material_task_refs/conversation_material_refs 的原引用加锁读取和软归档，必须保留原 IN 精确集合并增加 min/max PK 范围与准确 PRIMARY 访问路径；不能因密集页面退化为扫描全部历史。min/max 不依赖输入排序，空批不发引用 SQL，游标使用最大 PK。素材 ref→usage 锁序及原计数协议不变，计数 helper 的已有逐计数更新预算须独立报告，不能用有界返回行数声称整批固定 SQL 数。稠密/稀疏 5,000 条、无序、空批、外会话空洞、重复释放及回滚须覆盖。

## 历史迁移阶段与准确允许变化

- 历史V4迁移只能验证该阶段的固定结构、触发器和v4标记，必须持有离线维护屏障。不得通过重放新建库schema中的INSERT ready，假称后续V6迁移完成；旧阶段输出必须明确不代表当前运行ready。当前运行入口仍验证全部当前结构及协议，无旧运行兼容开关。
- V6分镜与研究选择迁移在历史阶段之外独立执行。原历史业务列摘要包含interaction_gates，不能为了跨阶段通过而排除整张业务表或所有控制字段。
- 研究选择允许变化按迁移开始时准确gate/conversation与素材item/version集合确定；非目标行、原卡content/response/revision、零释放计数行mtime必须保持原摘要。缺行、额外行、无关控制变化或错误释放量均阻止ready。失败报告仅携带有界身份、字段名、计数和hash。
- 离线一次性SQLite摘要索引是明确维护例外：MySQL和正式原始备份保持权威；索引不保存正文、不进入服务运行、不复用断点，256MiB文件/4MiB缓存硬界。原卡正文读取前检查单行1MiB、每批100行且8MiB；纯标量表每批100行。每批MySQL事务必须关闭后才进行SQLite/文件I/O。PK点查、顺序扫描、无排序聚合在固定磁盘界内；资源失败和进程中断必须停在未ready，保留正式备份。详见[历史阶段与迁移校验](../../deploy/V6_HISTORICAL_MIGRATION.md)。

定向视频审片复用 `discovery_model_attempts` 现有业务唯一键与索引，不增加第二套模型容量。`video_read/video_review` 的原请求列表最多 2 行（协议 1 次 + 越界探测），与发现/参考分析共用全局有界 state/ctime 查询。摘要计算与 HTTPS 在 SQL 锁外；原 raw 文本回执有 256 KiB 持久化边界，解析失败不降级 completed 或清除原行。已知 V5/前一 V6 的列注释通过停写 `migrate_storyboards` 精确校验后更新，未知漂移拒绝，不在线兼容或迁移重发模型。见[审片迁移与SQL边界](../../deploy/V6_VIDEO_REVIEW_REQUESTS.md)。

审片共享账本原job读取使用idx_discovery_job准确范围；会话未决检查以同一SQL中started/unknown两个等值LIMIT1分支查询，不能以state IN加LIMIT或FORCE INDEX自行宣称有界。10k实测旧IN路径扫10001行，新等值分支各读1行；证据见定向审片专项。

导演当前编剧身份保存在每会话唯一的 `director_context_state.writer_task_id`，只指向原任务，不复制状态或授权。创建步骤受理、成功读取当前版本及准确稿件确认，在原父围栏事务中更新；立项成功同事务清空。历史版本查询与迟到完成不切换指针，回滚保留原值。恢复按会话唯一键和任务唯一键各至多一行，禁止遍历历史按 mtime 推测。新增表纳入离线迁移、启动结构校验和有界软删除。协议与查询证据见[上下文迁移](../../deploy/SOURCE_TODOS_CONTEXT.md)。

已确认参考的首次解析投影使用 `reference_analysis_dispatches`：实际视频选择、同组撤销和媒体受理分别同原事务维护 pending/withdrawn/attempted；首次 job 不因终态、取消或迟到发现清空。准确会话/ref 唯一键是跨轮次选择校验点，不授予付费生成授权；父锁和原准入/账本不变。pending 按会话/状态索引最多三行，不能扫描全部 selected 历史。停写转换先回填原尝试，再核验不可变点击与准确组/版本，只写新投影；专用 ready 标记与软删除同步接入。详见[上下文迁移](../../deploy/SOURCE_TODOS_CONTEXT.md)。

库内角色确认使用 `catalog_character_selections` 的对话/pack 唯一键；已确认造型数组最多 64 项、读取最多 16 KiB。搜索/get 不授予采用权限，实际卡片点击、精确素材版本、接续及回执原子提交。新编剧和计划发布校验实际采用角色及变体，父锁与 owner/lease/revision 围栏不变。待确认提示按 state 索引取三行，删除按原会话分页索引软删除。迁移由 `catalog_selection_v1` 阻断未完成启动；原已释放卡片素材引用可作版本证据，缺失时不得猜测授权。详见[角色确认](../../deploy/SOURCE_TODOS_CATALOG_SELECTION.md)。

设计图审看以 `design_review_states` 绑定准确输入／产物与原发布任务。同一父锁下随方案发布同步，换版或新生成任务重置 pending，重复原发布保留确认；用户点击只确认冻结版本，未选项不确认，付费审批独立。当前 run 待审看索引最多三行，原在途媒体索引最多三行探测；无逐图查询。移除和对话删除分页归档，存储盘点保留原引用。停写历史转换只重建 pending，不推断已确认，design_review_v1 ready 前禁止启动。见[设计图审看](../../deploy/SOURCE_TODOS_DESIGN_REVIEW.md)。

设计图自然语言确认只在 `db.enqueue` 新的真实 user 消息已通过原准入并持有父锁后执行，绑定到达时的 active_run／pending 版本及 confirmation_turn_id；重复请求先返回原 turn，不能确认后来完成的图片。普通消息不查审看表；确认句最多沿 pending 索引读101行探测、一次主键批写，匹配活动设计卡再按原事务结束并释放引用。部分引用不扩成全量，卡片版本不符则失效；原消息、确认、卡片状态和事件同时回滚，不额外接续或赋予付费权限。

### 可选素材向量

`material_embedding_inputs` 的 input_hash 业务唯一键绑定供应商模型配置、用途和文本摘要。
检索最多一条，文档批次最多 64 条。命中读取最多 768 KiB 原始向量。未命中先查累计预算，
有余量才锁定 `material_embedding_budget` 的 global 行，按输入唯一键当前读复查并批量预留。
回执用 uk_embedding_request_position 按原请求及其位置范围一次更新，影响行数不符整批回滚。
不在 SQL 事务中等待 HTTP。禁用时这两表不加入检索和写入路径。原始用户查询和密钥不入表。
请求身份和已占额度不得在索引切换或回退时删除。

`conversation_deletion.process_one` 的空页优化使用固定表名和索引白名单。
同轮第二次按会话及删除状态的主键范围读取只发生于第一张表返回零行，
总返回行数仍不超过一批，不增加写入表数。库存计数在线巡检只报告异常，
`material_usage_audit_required` 在 maintenance 阶段逐页记录数量，不在线覆盖计数。

## 2026-12-20 数据库整改约束

创建和复制会话的回执按账号与请求键唯一，必须与业务同事务提交。重复键依赖 MySQL 实际改行数，连接不得开启 CLIENT_FOUND_ROWS。归档不得释放请求身份。清理任务按会话、归档标志和主键续页，供应商未决判断必须覆盖已归档的原单。媒体准入分活动状态探测，保持原会话锁和限额。

工作区的生成列只供分页，路径前缀相同必须按完整路径核对顺序。维护脚本不得在 Python 中积累整库状态，离线临时库必须私有、限页、用完清理。报表以服务端有界输出和执行超时保护数据库。结构变更执行[离线迁移与验收](../../deploy/SQL_REMEDIATION_20261220.md)，未知结构禁止自动改写。

## 准入计数的键

queue_admission_usage 的 owner_id 保留 #00 至 #15，禁止真实账号使用 # 前缀。turns 和 media_jobs 持久化 admission_bucket，触发器按账号、桶顺序更新。director_conversation_queue 的 run_bucket 对应 director_queue_usage 的 run:00 至 run:15。旧空键和 global 停用。必须逐桶核账，禁止只比合计。见[迁移与边界](../../deploy/QUOTA_BUCKETS.md)。

## 媒体执行配额

media_queue_usage 和 media_resource_usage 必须使用业务范围加 bucket 的联合唯一键。media_jobs 持久化 execution_bucket、sandbox_bucket，重建和审计必须核对逐桶实际任务及终态待清理资源。已提交总数不得用于授权，跳锁错过空位时只允许一次至多 16 键的加锁复核。详见[SQL 边界和迁移](../../deploy/MEDIA_EXECUTION_BUCKETS.md)。

## 角色视图投影

素材馆沿用当前页的素材主键集合或列表复合索引，只额外投影不超过 2048 字节的默认云端图字段。工作台沿用原预览批读，导演检索仅在返回角色时按主键批读一次，最多为列表上限加一，导演工具本身最多返回 20 条。读取默认图、视图数量和清单内路径存在性，禁止将整包 metadata 或 file_index 送到调用方。版本不匹配或软删除时不补图。详情和历史绑定使用原不可变 descriptor，不追加逐项 SQL。上述查询均为无锁读，不改变事务、索引、引用或 Redis。

事务正文或提交失败时，回滚、游标与连接退出错误单独记录，保留第一异常及其原因链。只有 commit 正常返回后才能独立发布派生提示。提交已确认时关闭或通知失败不得改变已受理结果。提交回执丢失不推断成功或失败，不自动重提。

## 积分、执行和成本六表

基础及素材协议就绪后，按[离线清单](../../deploy/providers/credit-migration.md)验证原表、权限和容量。维护期间先停所有写入，完整快照并在独立空库恢复，比对原库数据指纹后仅补缺表。已有部分表带数据或定义漂移必须中止。严禁通过应用账号执行 DDL 或启动时自动建表。已入账后回滚程序也须保留全部交易。

## 媒体执行和到期清理

直连任务、原审批、绑定、解冻与发布使用现有唯一键和事务。写入前后均须保证恢复读取有界，包括 MySQL 二进制 JSON 存储大小。执行期不得在数据库锁中等待供应商、文件、子进程或对象传输。按[调度 SQL](../../deploy/providers/direct-dispatch.md)、[占用扫描](../../deploy/providers/direct-execution.md)和[到期扫描](../../deploy/providers/credit-expiry.md)复核逐项锁序、LIMIT 和分页。没有新增表、索引、触发器或 Redis 键。

[直连编辑](../../deploy/providers/direct-reference.md)在原会话锁内按 uk_asset_id 批量复核已完成附件，限定同一会话、未删除状态、ID 数和单行 JSON 大小。取件前提交事务。发单前再次锁内校验原版本。禁止在锁内等待下载、解码或签名。

## 积分对客查询

按登录主体与有界主键游标读账，单订单在同一只读快照批量取明细，禁止逐行查账、锁定付款行或使用外部费用反推余额。缺失或矛盾拒绝返回。见[查询索引及核验](../../deploy/providers/credit-views.md)。

## 直连生成的方案写回

只查询本批已核销目标的确定性资产 ID，限定当前对话、数量和引用大小。使用已有唯一索引。提交时在会话及原租约下重核原引用和审批，同事务更新清单、投影、审看和终态。无新表或索引。 恢复与验收见[交付写回](../../deploy/providers/direct-publication.md)。

## 生成通道停写

切换不重建素材表。保存私有全库快照，隔离恢复核验结构和业务数据摘要。经授权停止的旧任务按原主键关闭队列、释放引用，保留未核实的外部事实，不凭本地终止构造供应商退款。
