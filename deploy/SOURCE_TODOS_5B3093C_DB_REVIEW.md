# 5b3093c 追源数据库审计与阻断项

2026-12-22。源 ott/ai-tool 的 a2c51887b → 5b3093cef。目标原审查 4fe6e20，补审同步至 9229a3a。期间变更涉及角色工具与提示，未改以下 SQL。按[追源数据库审计红线](../docs/standards/12-testing-release.md#追源数据库审计红线)登记。当前为迁移前审计，未放行功能合入。表名和 SQL 位置按目标版本，除专列实测外均为静态判断。

## 数据库影响与 TODO

| 能力 | 目标入口、表与访问依据 | 结论与待办 |
|---|---|---|
| T01 混编与禁音 | core/orchestrator.py 编译、post_assemble.py 合片本身不查库。改变音频引用会影响 generation_plans 的会话与 run 唯一记录、approvals 的审批范围、media_jobs 的输入及产物 | 暂无新表依据。核验报价与音轨变化后旧确认失效，历史产物不被覆盖，重放不重扣 |
| T02 多卡 | shared/interactions.py:187,231,262,401,411,519,541，api/history.py:73，shared/director_context.py:120。interaction_gates 用 uk_interaction_gate 和会话内 uk_interaction_dedupe。interaction_receipts 以会话和 request_id 去重。turns.uk_turn_dedupe、conversation_events.uk_event_sequence 保证各自身份 | 单活跃卡由应用约束。不能仅扩大 LIMIT。定义持久组 ID、成员、封组状态和最后接续唯一键。复用已有 gate 索引，组查询须验证会话、组、状态、软删除、稳定游标前缀。先测后决定是否单列组表 |
| T03 探测与重搜 | shared/media.py:242,595–624 → shared/research_selection.py:34,65,84,101,154,177,252。research_selection_groups 按原任务和模态唯一，research_selection_candidates 按组和 token 唯一，reference_candidates 与 reference_analysis_dispatches 按会话和 ref 唯一 | 独立函数的预检和落库间隙由会话级准入保护，见下文复验。新增探测不能占用确认坑位也不能无限累积。按会话、模态、主题和代次定位当前组，迟到旧结果不得覆盖较新决定。先验证复用现有 available 的授权边界，探测来源和直接链接须能区分 |
| T04 旧作改稿 | shared/script_confirmation.py:70,93,104,139 对 creative_plans 按会话与 run 唯一键锁定。scriptwriter_tasks 和 storyboard_tasks 以任务 ID 唯一。两类 operations 以 input_id、call_key 去重，以 task_id、revision 定位版本。编剧另有 task_id、artifact_version 唯一键 | 任务版本不能证明原作品未改变。任务快照冻结项目、run、方案版本、内容摘要与素材版本，回填在会话锁下复核。当前 creative_plans 没有独立编剧任务列，先核实工作区能否按 run 直达原任务，禁止遍历历史 JSON 找最近稿 |
| T05 编剧路由 | shared/scriptwriters.py:106,158,217 和 dsh-worker/scriptwriter.py:174。conversation_agent_settings、scriptwriter_tasks.effective_settings、director_model_requests.uk_director_model_request | 暂无新增表依据。核对路由变化前后模型预留、纠错、旧任务恢复次数及停用配置后的原请求对账 |
| T06 弱命中 | shared/catalog_selection.py:29,45,65,72,135,148。catalog_character_selections.uk_catalog_selection 按会话与角色包唯一。素材按 material_items.uk_material_entity 批读，再按 conversation_material_refs 精确版本核对 | 搜索单次最多 20 条，待选展示只取 3 条。弱命中不能直接写 pending，不能降级已有强命中。验证同包跨卡不同变体的并发合并和软删除 |
| T07 引用与历史 | frontend/studio.js → api/history.py 和 api/event_reads.py。conversation_events 用 ix_event_live 按会话、软删除、seq 游标读，ix_event_ref 按引用补上下文 | CSS 排版本身无 SQL。跨页卡片和预览会放大读取，按页批取准确身份、限制总字节，禁止逐卡查库或按最新版重建旧引用 |
| T08 多标签与诊断 | api/auth.py:42,77，conversations.uk_conversation_id 精确定位后校验 owner。多标签订阅涉及 conversation_events、sse_quota_usage。诊断复制使用已授权页面字段 | 禁止复制动作额外查询全用户信息。复测多标签开流、冷缓存、撤销登录和跨账号隔离。未决定的管理员或邀请码需求须另审 |

## 已执行的数据库验证

线上只查询 information_schema.statistics，限定本节 16 表、最多 501 行和 2 秒。与隔离库按表、索引、位置、列、唯一性、可见性排序比对，双方均为 214 条索引列记录，摘要相同。范围为 T02 的两张交互表、turns、conversation_events、conversations，T03 四张搜索和分派表，T04 四张编剧分镜任务与操作表、creative_plans、conversation_material_refs 和 T06 的 catalog_character_selections。未核对全部字段、索引前缀长度、触发器和生产数据分布。

隔离 MySQL 由 tests/check_real_machine_expansion.py 的 RealMySQL 创建并回收。以下为 EXPLAIN ANALYZE 读算子实测输出行数，不能外推生产耗时或锁数。

| 路径与样本 | 现有计划 | 对照与结论 |
|---|---|---|
| 同会话 1000 张已答，pending、refreshing 各 1 张 | idx_interaction_active 按 conversation_id、state、is_deleted 两段读取 2 行，ORDER BY id LIMIT 2 有 Sort | 只取 gate_id 且按 state,id LIMIT 9 的实验无 Sort。9 只是实验值。若需全局时间顺序，在有界全集内恢复顺序，不改变产品语义 |
| 同会话素材 1000 条软删、32 条有效 | material_snapshot 按 idx_conversation_material_current 的 conversation_id、is_deleted 读取 32 行，再按 id 排序，默认 LIMIT 2001 | 同索引按 item_id,id 对照无 Sort。先查快照消费及顺序敏感摘要。频繁改稿优先按所需素材批量核对，避免每次读全会话 |
| 待确认预算 | idx_research_group_pending 以 conversation_id、state、is_deleted 覆盖读取，LIMIT 129 返回 129 | 索引有效，仍存在下述业务上限问题 |

### 阻断项与验证方法

1. 在隔离库构造同会话 126 个 pending 组。分三个事务先后执行 available_budget 均通过，再以三个不同任务调用 record_completion，每个 image_search 返回一个合法图片候选。最终有界读得到 129，超过 MAX_GROUPS 128。只复现了数据库函数调用顺序，未证明上线调度必然允许该组合。若未来允许同会话并行多个搜索，须先在原会话锁内按任务身份预留可产生的组数，完成时原子转换，失败、取消、超时、接管及归档恰好释放一次。不得丢弃已完成的结果。
2. _matching 以 idx_research_candidate_token 按会话、token、usable、软删除读，最多返回 1601 条。available 不计入 pending，重复探测同一 token 可能积累可匹配行。decide 按 token 撤销其他组选中，media.py 对未处于 analyzing 的同 ref 可重写来源。必须测试跨主题重复、旧结果迟到、已解析重搜及授权保留，禁止按显示名归并。
3. respond 先锁所属会话、查幂等回执再锁 gate，随后写接续、回复、回执和事件。expire_one 先按 idx_interaction_expiry 读最早一项，再 SKIP LOCKED 锁会话。需验证最早会话持续竞争时后续过期项是否饥饿。刷新现在按会话锁取最多两条，须改为准确身份。组完成与单卡回执分别去重，禁止逐张卡持锁回表。以两个 API 实例验证末卡竞争、死锁回滚和主事务提交前后退出。
4. 所有新增持久状态同步 shared/conversation_deletion.py 的分页软删除、schema 校验和恢复演练。旧卡独立成组，原付费请求、确认、模板和素材历史逐项校验。停写备份后在空库验证转换与回退。写入多卡后禁止直接启动只支持单卡的旧版本。
5. 实现后仍须补变更 SQL 全清单、实际选择索引、扫描和回表、连接占用及锁等待、热点长历史和十万到达测试，覆盖配额释放、缓存失效和恢复。以上均未作为已通过项。

## v7 后 T01 与 T03 准入复验

T03 的 129 组样本直接调用底层方法，绕过 shared/media.py 的 media_workspace.admit。真实路径在会话锁下通过 ix_media_conversation_active 对 queued、running 各限 3 项并总限 3 项，只允许一个分析与一个独立搜索重叠。隔离 MySQL 和 Redis 下运行 check_v6_research_selection.ResearchSelection.test_concurrent_search_admission_reserves_one_job_with_two_group_headroom，MEDIA_RESEARCH_PARALLEL_ENABLED 分别为 0、1 均通过。126 组并发提交两次只受理一个，完成后 127 组，下一次拒绝。当前无多搜索超限证据，保留现有互斥，探测和主题替换另验。

T01 只在现有段、镜头上选择混音预设和声音引用，未增加任何 SQL、队列、重试、远程调用或协议。无历史改写。既有审批、报价和提交使用编译后的镜头，既有产物保留。发布前检查在途、备份和 Nginx，按提交同步，回退恢复原编译文件。新增 tests/check_v7_plan_audio.py 使用 V6_MATERIALS.md 的精确素材视图与临时私有工作区，原逻辑四处断言失败，修改后四项通过，FFmpeg 实际合片分窗检测 320 Hz 背景与后段 960 Hz 信号。素材用合成信号替代真人对白，不调用供应商。提交音频、合片可用性、验收和报价 17 项通过。十万到达隔离检查放行 3、拒绝 99997，恢复与过程检查通过，未模拟十万路同时合片。

## T05 编剧路由及改时长

本批不改表、索引、SQL、锁顺序、连接、限额或队列。使用原任务 session_ref 下有字节上限的会话对象保存反问中的 pending_duration_sec 或 editable_line_ids，完成时清除。操作参数继续纳入原请求指纹，旧稿按原版本读取。公开 view 收窄，冻结配置留在宿主。原操作归档失败沿用原身份恢复。非法组合在模型调用前拒绝，供应商已返回的不合规稿按回执校验失败处理，禁止自动重发。

发布前检查活跃任务及编剧待反问，备份文件和配置，校验 Nginx，统一切换三个导演实例。回退前先停止接收新改稿，保留反问对象和原操作，禁止旧代码继续处理带新约束的待答稿。验证 check_scriptwriter_tools 的 test_whole_video_duration_revision_survives_cold_read，使用隔离 MySQL、真实 CLI 和注入的模型回执。十万请求同时到达演练放行 3、限流 99997，恢复和过程审查通过，未验证十万次编剧生成。

## T06 角色检索与确认

API 与导演在既有 Milvus 召回范围内使用相同排序，精确 ID 判定仅适用于已召回文档。分词复用当前候选词频，不改变索引、训练或物化数据。导演最多登记 20 个结果，弱命中不写 catalog_character_selections，既有会话围栏、唯一键与确认版本校验不变。无新增查表、重试或异步任务。历史待选保持原状。测试覆盖先弱后强再弱、版本变化与未授权绑定。十万到达准入与恢复检查通过，不代表十万次向量检索吞吐。发布前检查在途、配置和 Nginx，统一更新导演并滚动 API，核对实际搜索。回退恢复备份再滚动服务，无数据转换。

T06 跳过文案只消费已有卡片字段，不改变 API、事件、数据库、付费权限或查询次数。浏览器验证实时卡片与只读历史、设计图跳过与拒绝。静态发布使用新不可变目录，入口重载后核验公开脚本，回退恢复上一目录及 Nginx 配置。

## T02 先行设计与恢复矩阵

| 场景 | 写入边界与恢复 |
|---|---|
| 多个独立问题 | ask_user 通过 parallel 显式附加最多三个独立选择。宿主在统一超时内预解素材，锁会话后复核租约和工作区，一次事务发布。组内不接受剧本、设计审看或原片直发，保持专用确认。总选项不超过单卡的 12 个。 |
| 进程退出或重复创建 | 以原输入和整组规格派生稳定身份，按 gate_id 唯一索引批读原卡，事务回滚不可见，提交后读原版本。已有活动组不允许普通卡整体覆盖。 |
| 逆序、跨实例与重复末卡 | 原会话锁串行化，回复按 gate_id、revision、request_id 落库，立即投递每次事实。按组成员唯一键批读状态，只有最后一张成功答复带完成标记，无额外队列任务。 |
| 刷新、失租或迟到 | 原卡 revision、turn、job 精确匹配。活动索引取至多 4 加哨兵 1。刷新不改变组身份，候选来源不得与同组其他卡交叠。 |
| 取消、超时、归档、回退 | 过期或已失效成员不能计作已答。计划变动失效整组。沿用原表分页清理，保留旧模板、单卡和历史。回退前停写并排空多卡，不允许单卡旧代码处理活动组。 |

T02 SQL 核对。无新表、列或迁移。create_group 复用原会话锁和 lease，既有 gate_id 唯一键批读最多四张，批写新卡，按组一次读取父轮素材引用，以有界批次写引用并按版本有序累加。每张卡独立执行原领域授权与事件写入。respond 增加一次至多四张的唯一键批读，重复请求先读原回执。_active、历史、设计确认和工作记忆用 idx_interaction_active，最多四张加一条哨兵，刷新按原轮次或任务筛至两条查冲突。过期与失效沿用单卡终态和独立引用释放。原生追加与收尾按 ix_turn_active 会话、状态、软删除及顺序读取，候选限已准入任务，原审批、媒体、编辑和刷新不参与追加。回退前须检查活动组及已附属输入，先排空再还原备份。发布涉及 API、导演、媒体，统一更新，前端按独立不可变目录发布。验证覆盖隔离 SQL、原生会话与受控模型、浏览器和准入恢复。未验证十万组卡同时完成。

发布先更新前端静态目录以隔离每张卡草稿，再开启后端。真实浏览器已验证重载、重复快照、超时回执和读历史。五套正式验收共 61 项通过，过程与工具路径无待复核项。原生会话使用本地受控模型，未提交付费任务。队列 35 项与十万到达演练通过，集群准入 3，限流 99997，恢复与过程审查通过。

## T03 探测与主题替换

复用 research_selection_groups.state 的 VARCHAR(16) 保存 probe，候选 usable 初值为 0。无需 DDL、回填或清除历史。主题取原任务 payload，选择与分析授权使用服务端组 ID 和真实点击。探测完成不写 reference_candidates，选择事务只登记所选项。普通重搜只在成功且有候选时替换同用途、同媒体、同显式主题的 pending 组。刷新和组合卡保留原版本事务。原请求超时、取消和迟到结果继续受媒体租约与工作区约束。

会话锁内按 idx_research_group_pending 最多读 129 行，原任务走 uk_media_id 批取最多 128 个主题，活跃卡上限 4 加哨兵，更新范围最多 128 组各 12 项。恢复仅展示前 6 组，与最多 64 个分析 ID 合并一次唯一键批查，禁止逐组回源。验证 check_working_memory_restore 的 EXPLAIN ANALYZE 及 check_v6_research_selection。发布按部署清单停写后同步 API、导演及媒体实例。回退前停写并核查 probe 组，不得将其转为普通可用候选或重放外部请求。

## T05 明确更新原稿提示词

沿用 interaction_receipts 的请求摘要、turns.payload 和不可变编剧输入对象，不增加 DDL。仅当前编剧卡 custom 请求可指定 refresh_prompt=true。点击时核对任务、原稿和修订并记录当前选择摘要。准备和预留时按输入 ID、会话、来源和有效租约核对，角色策略、用户选择和副本按各自唯一键读取。副本对象只在事务外读取。模型与生成设置保持原值，输入对象和结果会话冻结本次正文，失败不写当前会话。重试只读原回执，设置变化返回具体冲突，不能重放。原稿保留，禁止继承生成授权。

先发布 API 与导演，再通过不可变目录发布前端。检查 check_writer_confirmation、check_scriptwriter_tools、浏览器修改要求和 API 回执。回退先切回原静态根并排空已受理的改稿，保留历史版本及请求对象。

## T04 已有作品改稿与恢复

沿用 conversations 归属、workspace 中原 run 对象以及 creative_plans 会话和作品唯一键。无独立项目的本系统以会话隔离，拒绝外部项目身份。无新增表、列、队列、进程及数据迁移。原任务按不可变 task_id 和当前 revision 读取。首次改稿在已有会话租约内取原方案版本、摘要和对象，事务外单文件恢复，再校验后才预留模型请求。存在原片时按会话索引读取最多 64 个解析身份加一个哨兵，要求唯一命中，按原操作版本读取归档。禁止猜测文件或按名称跨户绑定。

改稿和分镜预留、发布、恢复、回填时核对原对象。取消、租约丢失和迟到结果不能覆盖新方案。重复输入读取原步骤，未知按原操作对账。单稿最多 100 镜，受原字节和角色数上限约束。混编、不可改写模板、模板跳过或复用镜头在模型请求前拒绝。回填沿用历史归档和付费授权失效。回退须先排空任务，保留会话快照和旧版作品，禁止将已绑定的改稿从旧版入口重新立项。

按部署清单发布。check_script_handoff 通过真实隔离 SQL、编译器、卡片、受控模型与操作账本验证首次改稿和二次修订。另将 T01 四个编译和音轨用例纳入统一清单，运行使用离线精确素材版本，实际混音由 FFmpeg 核验。

### T07、T08 实施及发布复核

同组横滑只合并当前历史页内同组且成员清单一致的卡片，按成员顺序显示，单组最多四张。草稿、响应、回放复用各自卡号。引用预览取点击时的素材标识和版本，不按标题二次遍历历史。发送时剔除预览对象，只沿用原有附件标识和引用说明。工作区路径不作为授权依据。

深链拒绝冲突参数，详情按目标 ID 校验。复制仅取当前已加载的授权会话、作品、排查编号，不增加跨户接口、常驻进程、SQL 查询或表结构。切换关闭浮层，流由当前标签独立管理。权限及租约仍由 DS 校验。发布和回退均切换不可变静态目录，检查首页版本、三项静态文件及 Nginx，单独验证多标签、剪贴板权限拒绝、历史回放和卡片焦点。
