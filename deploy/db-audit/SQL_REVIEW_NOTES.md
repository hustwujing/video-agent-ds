# SQL 审查依据与边界

本轮以代码调用点及其完整函数为单位审查。`FINAL_SQL_REVIEW.json` 绑定源文件、函数、schema、数值配置和证据摘要；生成器本身不能批准 SQL。审查人标识为 Codex，不能解释为 DBA 的人工签字。业务基础表、有限派生集、MySQL 元数据和本地 SQLite 分开评价。

执行计划只证明所记录 SQL、代表参数及当时数据分布。`no matching row in const table` 不能证明有界历史扫描；这类访问还必须核对完整唯一键。历史规模用例的 EXPLAIN ANALYZE 与真实 HTTP 到达验证是另外的证据。没有穷举全部参数组合，不将优化器估算行数写成实际扫描行数。

## 共用判定规则

- 完整 PRIMARY/UNIQUE 等值定位最多匹配一行；残余 owner、lease、revision、is_deleted 条件可以拒绝该行，不扩大定位范围。只有 job_id/conversation_id 而缺少业务唯一键其余列时，不适用“一行”结论。
- 有限主键／唯一键 IN 最多探测当前批次数量，批次必须来自相应服务端边界。返回 LIMIT 不单独证明扫描上限；索引等值前缀、范围及排序必须一起核对。
- 多状态排序只允许作用于由准入限制的活跃集合，或先分状态取得有限队首。`SKIP LOCKED` 的 LIMIT 限制成功取得的行数，可能跳过其他事务持有的活动行，不能宣称引擎只访问一行。候选读取不授予任务，原锁和状态复核保留。
- INSERT VALUES／有限 executemany 没有 SELECT 扫描计划，但必须审查唯一冲突、触发器及输入数量。新增记录的 MySQL 触发器只维护原 NEW/OLD 对应固定小集合，不遍历历史。
- 正常读取与写入保留软删除条件。不可变请求回执、外部在途占用、唯一身份冲突、备份及物理对象保留审计包含归档行，是明确的业务例外；归档不代表外部请求已结算。
- API 的 SQL 调用受 API 入口和连接预算限制；后台受同角色部署数均分的本地执行池、原 SQL 全局准入及租约限制。本文不新增独立额度。SQL 连接、语句、锁等待使用既有超时，事务提交后再通知 Redis。

## API、导演工具与历史

`api/auth.py` 的 token_hash 和 conversation id 是完整唯一定位，owner 和有效期不能由客户端绕过。`api/pagination.py` 的授权仍在读取前进行。`api/main.py` 的账号／会话／附件／票据写入均保留原身份键；历史分页固定 `ix_event_live(conversation_id,is_deleted,seq)`，至多 EVENT_BATCH_SIZE。附件批量读取仅针对本次有界输入；上传远端校验在事务外，提交时重新锁票据／会话；重复消息沿原 dedupe_key 回读。

`api/history.py` 基础窗口至多 EVENT_BATCH_SIZE+1，补齐状态的 IN 集合来自本页和有界活动任务。活跃 turns/media 受账号准入约束，确认卡受 APPROVAL_ACTIVE_LIMIT 限制，interaction 保留单活动卡不变量和两行越界探针。三种活动读取明确选择状态前缀索引，不能退化到会话历史；事件 ref/turn 补齐使用对应索引，有限集合内部排序可接受。`api/studio.py` 的任务状态为唯一键、文件和 run 列表为稳定索引游标；删除前仍检查活跃任务、原外部未决请求及 cleanup。

`dsh-worker/main.py`、`dsh-worker/tools.py` 对 turns/media/approval/creative plan 的定位保留会话与当前 lease。活跃 agent_edit 属于媒体准入集合；确认数量读取至多 APPROVAL_ACTIVE_LIMIT，使用 ix_approval_conv，创建确认仍持有会话锁。方案、附件导入和工具回执的集合受既有输入／workspace／包大小限制，不以工具名称授权付费调用。`edit-worker/agent_job.py` 的 revision 更新列表沿 job/revision 游标；原 execution_revision 与更新身份不互换。

## 素材与引用

`api/materials.py` 的物理排序键、四种筛选索引、上传候选预算、继续游标与活跃进程上限见 [整改说明](../SQL_BOUNDED_REMEDIATION.md)。详情的版本／文件／上传历史／进程缓存列表均仅返回当前页，不聚合全库。素材权限冲突校验同时检查 slug/entity 两个唯一键，最多两行，包含归档身份；上传者权限和发布时全局 revision 锁仍需再次检查。

`shared/materials.py` 的发布由 material_release_state 全局行串行，当前素材与精确版本、变更、文件、字段、检索文档及引用投影原子提交。包展开／文件数量和文档数量受既有素材配置限制；不能把单素材可含多文件误写为一行。引用读取受 CONVERSATION_MATERIAL_REF_LIMIT，复制和继承越界明确失败。release_approvals 的最坏权威引用集合是 APPROVAL_ACTIVE_LIMIT × CONVERSATION_MATERIAL_REF_LIMIT，聚合是这个有限集合，不是每个热门素材全部历史引用。引用行先于按 item/version 排序的 usage 行锁定，禁止旧审计结果覆盖并发增减。

`shared/material_sync.py` 的两路唯一冲突查询、`shared/catalog_service.py` 的精确版本、`shared/material_search.py` 的 doc_key 与有限 doc_key IN、`shared/library_paths.py` 的任务／会话精确版本引用，均保留当前任务固定素材版本。普通历史快照固定 revision 与主键高水位，每批最多 128，事务外间歇；总结果仍受 LIBRARY_MAX_ITEMS 限制，完整快照总成本不是常数。

`shared/material_indexer.py` 的控制状态和候选 collection 通过业务唯一键及原 leader token 更新。重建沿 idx_material_search_active_page 分页，版本查询只针对当前批的唯一元组。原 RR 快照需要遍历全部有效检索文档并生成磁盘 SQLite 投影，这是受单 leader 控制的完整重建工作，存在长快照和本地磁盘 I/O 成本；本轮没有宣称将其改成常数成本或事务外快照。在线 usage 巡检每批最多 128，只检查非负和零／存在性，不再精确 COUNT 或修复。它不保证发现所有正数计数漂移，精确审计须离线。

## 队列、外部请求与事件

`shared/db.py`、`shared/turns.py`、`shared/director_queue.py`、`shared/director_inbox.py` 的幂等受理、同会话 FIFO、owner 公平和全局 running 计数仍在原事务内。owner/conversation 队首取索引端点；过期与 orphan 修复每轮有界（MAX_ORPHAN_REPAIRS_PER_CLAIM=8）。活跃轮次使用 ix_turn_active，账号其他有效 lease 的计数范围由 DIRECTOR_OWNER_CONCURRENCY 限制。追加最多 QUEUE_OWNER_LIMIT，不扫描历史输入；取消、封口、接管及迟到确认保留原 native_message_id/origin_turn_id。

`shared/media.py`、`shared/media_queue.py` 的选择和续办使用既有 category/owner/phase 队首索引及 MEDIA_CLAIM_SCAN_LIMIT，分配前锁原全局、账号和任务权威，状态和投影一起提交。进度定位增加事件自身生成摘要，仍复核原 item_id，仍先校验当前 lease、running 和取消。任务内 provider 汇总范围是原任务明确生成范围及固定 tier 请求键，不是全表；不得将 job_id 误判为唯一键。当前任务执行摘要只读最近 400 条进度，用户输入和结果集合保留既有输入上限。

`shared/provider.py`、`shared/provider_capacity.py`、`shared/generation_receipts.py` 的外部调用先持久化原 job/request_key；全局 mutex 串行检查在途与一分钟速率，索引状态／时间范围至多读取配置额度。归档未知请求继续占用，迟到回执只补原记录。任务内多请求范围由授权的素材集合、固定 route/tier 及原请求幂等控制，不能按一次 task_id 查询证明其全部汇总常数成本。未决数量按原状态判断，不能自动重提或退款。

`shared/model_requests.py` 和 `shared/discovery_models.py` 保留原 global→job／会话→job→模型准入锁及预算；未决请求与容量使用有限状态分支。发现模型每任务受 MAX_CALLS 限制；网关每任务受 requests_left/tokens_left。`shared/external_reconciliation.py`、模型 expire_one 每状态取一个到期队首，保持原到期／id 合并顺序，不以候选身份绕过原请求 token。

`edit-worker/aliyun.py` 的沙箱分配／清理按 job+attempt_no 唯一键和不可变 allocation_token；清理批次受既有限额限制。`shared/sandbox_agents.py`、`shared/sandbox_authority.py` 与 `model-gateway/main.py` 仍以原 job/execution/revision/capability 授权，不因回执或索引查询恢复旧权限。`shared/lease.py` 保持权威及投影同事务续租。`shared/conversation_deletion.py` 每批原会话主键游标推进，引用先释放，原 provider 未决保护保留；跨会话按 next_at/id 轮转不改变每会话清理顺序。

`shared/admission.py.check` 保留原容量和请求内负数保护，不再读 queue_corrupt。独立 `shared/admission_audit.py` 的每类一致快照仍是受控活动范围完整读取：最多 100001 条活动任务和 100002 条非零投影，默认每 SELECT 2 秒，沿新增类别索引排除历史零计数；只报 ERROR、不阻断或修复。调度／结果分别沿 singleton 与类别唯一键，固定六类 due 索引候选，同连接会话锁＋租约 fence 防重叠和迟到发布。详细逐函数边界见 [准入对账](../ADMISSION_AUDIT.md)。不是 O(1) 或十万到达认证。

## 确认、SSE 与轻量辅助

`shared/generation_scope.py`、`shared/script_confirmation.py` 的方案业务键为 conversation+run；付费授权读原 approval id，consume 与媒体任务提交原子一致。同步只读取原有有限活动确认集合，并按原范围比较失效，不能因更新索引跳过内容 hash。`shared/interactions.py` 的 gate/receipt 唯一键、单活动卡和修订校验保持；状态分页、过期扫描分别用对应索引。`shared/interaction_media.py` 的附件补齐限于卡片有效选项。

`shared/sse_limit.py` 三个 scope 分支各至多 B，去重后处理 B，按 shard→owner→conversation→连接的原顺序锁定。实际删除前再查 token 和 expires，关闭与回收只能扣一次；最多 3B 个配额键，不能跳过 underflow 检查。`shared/accounts.py` 的登录会话清理按到期索引小批进行，不在登录路径扫描全部 token。`shared/priority_cache.py` 的账号刷新沿主键分页，用户消息判级没有 SQL 回源；Redis key/Lua 未改变。`shared/workflow.py`、`shared/task_sources.py` 是唯一身份读取；`shared/workspace_projection.py` 替换单个有 CONVERSATION_WORKSPACE_MAX_FILES 文件数限制的 workspace 的有效路径投影，保留同事务一致性。

## 明确的非在线扫描例外

1. `shared/maintenance.py` 的完整备份、原业务列指纹及空库恢复；`scripts/migrate_*.py`、backfill、人工授权 unknown 关闭：只能在真实停写维护屏障内操作，允许全量读取／回填。DDL 隐式提交，失败保留源数据与备份，不能靠 rollback 假装撤销。元数据 SHOW／information_schema/CALL 只检查固定 schema 和协议对象，不代表业务扫描计划。
2. `scripts/audit_db_projections.py` 的精确聚合和相关子查询：入口及每次 SQL 强制 require_offline，保留真实全量成本，只报告不修复。分页不能被解释为所有内部 COUNT 也已变成常数成本。
3. `scripts/storage_inventory.py` 的 MySQL 14 个来源表按 PK 高水位，每批 1–128，50–5000ms 事务外间歇；本地 SQLite 持久化 refs/seen/prefixes/checkpoints，最终差集统计和完整引用枚举是离线报告工作。分时观测不是一致快照，不能授权删除，包含归档引用。
4. `shared/material_cache.py` 的 quick/integrity check 和 v1→v2 启动总量重建是本地派生缓存全量例外；正常 GC 使用 rowid=1 字节数和有限 LRU 候选。SQLite 触发器跟随 ready 状态原子增减，缺失／负数阻断，原文件锁和 MySQL 引用保护保留。
5. 本地 SQLite 检索投影的建表／插入、主键分页和有限 sample 只读进程磁盘派生数据，不是跨实例权威。

运维脚本中的 active conversations、队列报告、外部 review 浏览使用固定上限／主键或时间索引游标。set_user_priority 与导入／示例发布使用明确账号或素材业务键，不批量改所有用户。离线例外不得移入请求线程、轮询或任意自动重试路径。

## 合入后的导演模型账本

`shared/director_model_requests.py` 沿全局模型容量锁→原会话 lease→实际 input turn 锁准入，单 input 请求数量受 DSH_MODEL_REQUEST_LIMIT；原 input/state、input/hash、conversation/lease/state 和 state 索引保护未知结果、幂等与全局在途。到期按 started/unknown 各一条队首合并，保留原 request_id、input_id 和期限；迟到完成不复活 expired_unknown。`scripts/migrate_director_model_requests.py` 是停写维护内新增两表并校验完整形状的例外，未决请求仍随会话清理保留原对账身份。

素材字段旧版本不参与活动失效范围，新增 idx_material_field_active。进程状态回收最多 128 条、保留死进程目录作为重试身份，下一周期继续；不得一次更新节点全部缓存历史。director_queue.advance 和 interaction refreshing 固定活动索引，原会话 FIFO／租约复核保留。

`f2e41db` 的 provider.remember 拒绝结算分支按 job/request_key 唯一锁原请求；accepted 或已有 task_id 报冲突，expired_unknown/closed_unknown 只补原证据，其余仅 submitting/unknown 可转 rejected，不推进父任务、不依赖已过期 lease 重新授权。

最后合入的沙箱创建拒绝恢复（0874831）：新增准备重试检查用完整 job_id/attempt_no 唯一键锁单行；拒绝回执读写用 allocation_token 唯一键，保留原 allocation 身份。准备检查仍 media→allocation，迟到拒绝只锁 allocation，不反向锁 media。expired_unknown 仅补证据、不恢复占位；已有 sandbox_id 的冲突回执继续 unknown。清理读取增加 receipt 列但范围仍是原 job/attempt 单行。其余错误文案和 SDK 创建捕获不增加在线 SQL 扫描。

cabea4c 的增量只补供应商终态错误字符串的有界、脱敏诊断；不根据错误文本决定拒绝或重提，不增加 SQL，不改变 request_key/task_id 核对、终态结算和本轮到期队首领取。
