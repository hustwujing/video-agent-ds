# V6 搜索参考持久选择围栏

实现位于 `shared/research_selection.py`，由原 `media.submit/finish`、`interactions.create/respond` 与 `Tools.plan` 调用。源 Pi `index.ts:1486/1527` 的待确认搜索阻止建案、已有角色参考不能无来源重画已迁到 SQL 执行围栏；不复制按名称推断、进程 Map 或单机控制面。此文记录迁移树验证，不表示生产迁移或发布完成。

## 身份与产品范围

实际源 `image_search` 是一次查询的一组图片（`images` 与 `preview_images` 为同组别名）；`reference_discover` 最多产生一个视频组和一个明确视觉任务的图片组。视频封面、已命中本地模板不冒充独立角色组。组身份为原 `discovery_job_id + modality` 的固定摘要，候选为原 `research_img:<12hex>` 或 `research_ref:<ref_id>`。多次搜索即使同名也独立，不合并为一个单选；未来生产者若新增多角色组结构须先扩协议，不能沿用名称猜测。

任务原结果新增有界 `research_groups[{group_id,modality,candidate_tokens}]`。模型展示时传准确 `research_group_id`；没传时仅允许所有候选唯一属于同一实际组。混组、未知 token、错误 modality 拒绝。选择组不等于模型调用、付费生成或创作确认授权。

## 状态、恢复与取消矩阵

| 事件 | 同一原事务中的结果 | 重复、迟到与恢复 |
|---|---|---|
| 搜索真实完成 | 原 job 终态、结果、候选组、原接续一起提交 | lease 失效拒绝；完成事务回滚保留原 running job，可用原结果再完成，不重发搜索 |
| 排队/运行取消 | 沿既有任务取消，终态前保留 cancelling | 取消后晚结果不创建组，不调度未提交依赖；已归档父会话也不创建组 |
| 选择 | owner、当前 card revision、原 pending 状态校验后更新准确组/候选、receipt、后续 turn | 原 request_id 重复返回原 receipt；并发不同请求仅一个有效；失败整事务回滚 |
| 明确跳过 | `skipped`，不授予任何候选使用权 | plan_init 可继续；引用已跳过候选仍拒绝 |
| 自定义反馈/取消卡片 | 不伪造选择或跳过 | 原待选组仍要求明确处理；重新展示原组不新增搜索 |
| 部分刷新 | 验证原 refresh job/turn/revision；只保留实际未刷新项，旧组 replaced，新组 pending | 旧版点击拒绝；刷新回滚不提前撤销原事实；刷新结果不自动选择 |
| 会话删除 | 原异步删除白名单新增两表，以 conversation/is_deleted/id 游标软归档 | 原身份/候选历史保留，归档后不可授权；不新增后台轮询器 |
| 旧部署升级 | 停写备份，按真实原 job 结果生成投影；准确已答选择恢复，旧待用卡失效 | 连续历史选择/明确跳过按原卡顺序恢复；歧义保持 pending 并计 needs_review，不推测授权 |

`plan_init` 在恢复文件/CLI 前及最终发布 SQL 事务内各检查一次 pending，覆盖文件工作期间新候选到达。所有带 research token 的 plan 路径必须精确已选；原未选 token 不因为图片存在而授权。角色定妆仅按准确 `research_<id>` pack 与 `source_refs/ref_images` 一致性检查；合法仅传 source_refs 的新建仍允许。存在角色参考而无目标/来源时拒绝歧义。明确 `layer_role=scene/style/prop` 豁免角色来源要求，仍不绕过引用授权。batch 最多 64 项，每项对象/payload先校验，非法结构为无副作用 ValueError；遍历最多 10000 节点、64 个引用。

## SQL 与资源边界

两表均使用无业务意义 BIGINT 主键、审计时间、软删除。`uk_research_job_modality` 保证每原任务每种媒介一组；候选 `uk_research_candidate(group_id,ref_token)` 去重。状态事实在 MySQL；不新增 Redis key、轮询、模型/供应商请求。原 API owner、卡片 revision、任务 lease、配额、commit 后唤醒全部保留。

| 函数/操作 | 新增往返上界与检查集合 | 索引/锁序 |
|---|---|---|
| submit discovery | 1 次 pending 探测，最多129行；126后拒绝新搜索 | idx_research_group_pending；原 parent→任务/准入锁 |
| finish discovery | 最多2组，每组1 INSERT +1批量候选INSERT；每组≤12候选 | 原 parent→原 job→组/候选；原结果/队列/接续同事务 |
| plan_init pending | 每阶段1次存在性 LIMIT1 | idx_research_group_pending |
| 角色无来源保护 | batch整个阶段最多1次已选角色组 LIMIT1，不逐项查询 | idx_research_group_purpose |
| 引用授权 | 有引用时2次批量查询；最多1601候选保护行、193组保护行 | idx_research_candidate_token 与 uk_research_group；无 JOIN/N+1 |
| 卡片绑定 | 显式组2读；推断组最多2读；部分刷新再2读/最多1批量写+2更新 | 组完整唯一键、idx_research_candidate_group；原会话锁内 |
| 点击 | 组1更新、当前候选1更新；实际选择时2更新 | 单组≤12；同 token 前次可用 selected 行≤1；原 parent→卡片→组→候选 |
| 删除 | 沿原 batch 配置、游标，有界读取及主键更新 | idx_research_group_page / idx_research_candidate_page |
| startup | 原协议读改成2个完整唯一protocol的IN查询，未增加往返 | runtime_protocol_state 唯一protocol；缺 research_selection_v1 ready 拒启动 |

128 是**当前 pending**预算，不把已选择、跳过、替换的历史永久计费。已准入尚未完成的预留由现有同会话 `active_media` 不变量保证：submit 已持有会话父锁，在可去重返回之后、插入任务之前检查全类别 queued/running 至多1；新搜索再确认 pending≤126；finish取得同父锁，将至多2组与原 job 完成一起提交。第二个并发提交在前者 queued/running 时被既有检查拒绝，不能两个都预留。无需增加重复 COUNT、预留表或新查询。测试在126组边界多连接竞争证明一个准入、完成127、下一次拒绝。

历史 selected 候选只保留当前有效选择；同 token 新选择会撤销旧 usable，不删除历史。在线 token 查询只有≤128×12 pending候选加≤64个当前selected候选；此为逻辑上限，不能仅因 SQL LIMIT 宣称扫描有界。3000条终态历史隔离 EXPLAIN 验证 token 与 pending 索引，详细计划及源码绑定审查放私有 `.data/source-migration/v6-research-sql-review.json`。其他语句的独立执行计划缺口明确保留，不把代码审查当容量认证。

## 停写迁移与恢复

运行入口 `scripts/migrate_research_selection.py --backup-dir <私有新目录>`。必须停止全部写者和独立SQL客户端、核对既有媒体/上游在途，取得 `maintenance.offline()` 排他屏障。先生成全库含触发器快照与 SHA；DDL设置5秒metadata lock超时，并在任何持久DDL前逐项验证所有已存在新表的完整结构。只创建新表，禁止运行时猜测旧schema。

离线回填按media_jobs物理主键100行keyset分页，批量查已投影job和仍存活父会话；历史卡按id100行分页。每张历史卡最多12 token、最多1537候选保护行；完整候选唯一属于同组才能恢复，歧义组撤销旧投影授权、重新pending并计数。原job结果、旧卡content/response、receipt、原素材和时间不改。旧 pending/refreshing 仅变 expired，按既有协议释放active引用；没有伪造新revision或用户点击。旧明确跳过能撤销同组更早选择。

回填幂等依据准确job/modality唯一键，未完成协议不能启动新服务；完整扫描确认pending≤128后才记ready。历史超限、形状错误、索引漂移均失败保留原数据与备份，写者必须保持停止。维护context退出释放技术锁不等于允许重启。原业务列仍逐表流式hash核对；三张允许准确目标变化的表另用 `scripts/research_migration_guard.py` 全行摘要与准确身份核验，禁止全表排除控制字段。仅原未删除 pending/refreshing、没有新group身份且含准确research token的卡可改为expired、清刷新指针；仅同gate与同conversation的实际active素材引用可释放；仅存在实际释放量的准确item/version计数可减对应值。目标行其他列、全部无关行、零释放计数行的mtime均必须不变；允许的mtime/released_at必须处于本次DB时间窗口。缺行、额外行、计数不符、无关状态/响应/revision变化均拒绝，完整校验后才写research ready，不用blocked写掩盖原事实。离线全历史扫描仅在维护模式，不进入在线路径。

临时SQLite只保存数值身份、摘要和计数，不保存业务正文，不是权威或恢复源；256MiB硬上限、4MiB页缓存，MySQL每批100行，旧卡3个JSON字段在正文读取前检查单行1MiB/整批8MiB预算。每批SQL事务关闭后才写SQLite；维护排他屏障持续持有。索引使用固定主键点查/顺序扫描、聚合与LIMIT1，不按历史规模内存排序。磁盘满、创建失败、进程中断均不能ready；正式原始备份保留，临时索引从不复用，恢复须重新核验。故障仅输出表、原数值身份、受检查字段、计数/hash，不输出content/response或签名URL。历史V4与当前V6分阶段契约见 [历史迁移修复](V6_HISTORICAL_MIGRATION.md)。

恢复使用已有 `maintenance.restore_into_empty`，仅允许空目标库；校验原快照完整SHA及原业务列摘要，再按部署流程切回。不得在原库删表回滚DDL或覆盖用户业务。尚未在生产执行本迁移，旧生产形状/数据量/磁盘空间、停服备份、空库恢复以及新旧服务全停切换仍属正式发布门槛。

## 删除入口可达性复核

正常API `api/studio.py::delete_conversation` 先锁原父会话，再拒绝父lease、queued/running turn、cleanup及所有kind的active media；`media.finish` 同样先父后job。因此正常删除不能越过仍有效的在途finish。删除专项中的父软删是**异常数据库状态故障注入**，不冒称正常API可达竞态。新增防御只处理搜索两类：保留原job结果、结算队列和释放素材；不发布已删父事件、不回排、不新建搜索授权。其他kind产物协议不在本次扩大。既有 `tests/check_provider_deletion.py::test_late_terminal_receipt_races_cleanup_without_reopening` 验证原供应商终态回执与清理并发，原task/receipt保留且不复活；这条路径不是有效在途finish。

## 验证证据与限制

研究运行围栏原 **23项**曾通过业务与过程验收（selection15、migration5、plan_tools3）；迁移专项现扩展为 **16项**，另增历史阶段 **6项**，实际最新报告与旧回归见 [历史迁移修复](V6_HISTORICAL_MIGRATION.md)。旧 `check_v4_interactions/check_v4_preview_tools/check_source_plan_tools` **34项通过**。规范链接检查与Python语法检查通过。新增三份独立过程report分别为私有 `.data/source-migration/check_v6_research_{selection,migration,plan_tools}-hooks.json`，各selector均有实际工具start/end、明确故障与断言引用；旧业务回归日志为 `research-legacy-regression.log`，不冒充旧套件全部已有过程hook。

新增真实隔离 MySQL/Redis、实际CLI与离线文件夹具用例覆盖原任务完成、精确选择、重复/越权/旧revision、并发点击、预算竞争、刷新、回滚、取消、删除、角色来源和无副作用非法batch；离线用例覆盖重复运行、完整结构漂移、旧卡失效、连续明确跳过、歧义和空库快照恢复。每例由统一 DirectToolEvidence 观察真实调用与 SQL 原身份，故障分类按实际 ValueError/LeaseLost/注入回滚预声明；无新增模型/供应商调用的结论来自真实账本查询。报告使用相应 `check_v6_research_*-hooks.json`；过程缺项不算通过。

这组回归不调用线上BOSS/LLM，不是生产迁移结果或十万用户到达认证。容量主验收另见 V6_CAPACITY；本变更不新增网络或后台请求，新增SQL仍需纳入全库最终审查和实际部署资源核对。

## 最终来源保护补验

保护同时覆盖编译后的真实来源。`update_ref_image`、`qc_repair`、batch、world/style/slot 等修改不能把仍存在的原研究角色 design 清空来源、改成其他 pack 或仅改 layer 后纯文生图；校验发生在原 workspace CAS 发布之前，失败不生成工具成功回执、不改变 SQL 授权。删除 design、明确使用另一个已确认 research pack+准确新 source_refs 的换角仍允许。旧 Take、付费身份与未变更素材沿原编译/归档流程保存，本保护不改写这些记录。源 Pi 只保护 add 两种入口，update/qc 清空是源已有缺口；本轮按最终来源不变量补齐，不把它描述为漏迁。

`char:research_<id>` 及 `#variant/@view`、对应裸 pack 变体均映射到同一原 research_img 授权身份，不是新的授权。模型原始输入还按当前 workspace 的原图片索引核对来源；令牌与其他 `uploaded_url` 拼接、或用原候选相对路径/URL 绕过选择明确拒绝。正常 token/带标题的 token 对象经服务端解析成具体路径后不受这个原始输入限制。原 `validate_plan_data` 已拒绝 local_path/url/cloud_asset_id 字段与绝对路径，这些旧有保护没有被误报为新漏洞或移除。索引读取沿生产者原 4 MiB/2048 条限制，约束常量统一在 shared.discovery_contract；仅一次有界本地核对，不逐引用查库。

无来源 add 即使提供 replaces_pack_id 也检查已选角色事实，随后在已有 state 上验证它是否为准确既有目标；不能用任意非 research pack 字符串绕过。前置与最终发布事务各最多一次原已选角色组 LIMIT1，新增编译后 provenance 检查为纯内存，不增加 SQL。token 变体仍合并进原≤64引用的批量 IN 查询。合法仅传准确 source_refs 的新建、scene/style/prop 新设计、原有合法非研究角色目标保持原语义；改变旧研究角色的 layer 不能抹掉其原来源。

`check_v6_research_design_guard.ResearchDesignGuard` 7 项使用隔离 SQL、真实 CLI、本地 FFmpeg 图片与对象归档，验证未知目标、update/qc/batch 清空、合法换角/删除、编译期间新确认、未选 char 变体和具体来源伪装。统一 runner 7 项过程全部通过（9.313秒）；精确故障规则位于 `tests/v6_final_guard_policies.py`。与原研究围栏及取消用例联跑31项通过（39.384秒）。私有证据 `check_v6_research_design_guard-process.json`、`v6-final-guards-fixed.log`。保留初次 token 类型识别过宽和测试误用既有禁止 local_path 字段的失败日志 `v6-final-guards.log`，修复后复验；不把初次失败抹掉。不含云模型/付费请求，不改变内容质量或自主工具选择的 needs_review。
