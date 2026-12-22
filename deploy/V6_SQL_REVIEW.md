# V6 SQL 审查与隔离证据

## 直连切换后的隔离预算

[隔离脚本](../tests/check_v6_sql_budget.py)覆盖 300 行历史上限下的公开进度归并与会话未决保护，
各限一条业务查询。100 个已冻结目标的正常及取消分支各限三条查询，分别锁定会话、租约任务、
读取原订单明细，明细按 uk_credit_target 索引最多取 101 行。取得快照后仅测试内存中的游标轮换，
不把它算作 100 次完整调度。原单恢复用实际审批、冻结和租约，传输及原回执归档为替身。
视频只查原受理项，已交付、失败及失租不得查单，未确认的同步图片不得重发。
以上为待验证断言。未新增生产 SQL、表或服务，原版数字不能作为现版实测。

### 参考分析请求的准入预算

`check_v6_sql_budget.py` 分别核对同一数据库内第一次申请、另一任务申请、原结果重读。
旧断言按每次写入再锁定资源行计数。现行实现优先按唯一键锁定已有资源，仅在缺行时获取有界命名锁并补行，
避免第一次插入回滚时并发写入者相互等待。保留会话、租约、任务、原请求、模型策略、数据库时间、在途及速率检查。
新任务常态 11 条，首次缺行多 2 条，原任务复用 4 条。测试比较冷热路径的完整 SQL 序列，
限制额外两条只能用于首次命名锁和建行。命名锁仅随当前数据库会话持有，连接关闭后释放。
竞争回滚及超时没有提交意图的验证见 `tests/test_admission_owner_lock.py`。

### 发现模型的任务锁与回执

相对 `042e521`，媒体 Worker 中的图片搜索、参考检索、参考分析与审片共享
[预约和回执](../shared/discovery_models.py)。每次预约一笔事务，回执另一笔事务。
二者各占一个连接，外呼期间均不持有事务。普通搜索和审片的热预约 9 条业务 SQL，
参考分析另有策略和步骤各一条。首次缺行、重读与共享准入规则见上节。

| 语句 | 绑定与计划要求 | 事务和故障处理 |
|---|---|---|
| 锁当前任务 | `uk_media_id(id)` 定位一行，再验原会话、租约、数据库时间和未删除。仅取类别、状态、取消标记及条件载荷，只有参考分析返回冻结的 payload | 先定位会话并锁会话，再锁该任务、原请求，最后按需锁模型名额。身份变化按失租终止，未通过校验不建意图 |
| 结算原单 | 按 `uk_discovery_request(job_id,request_key)` 唯一键做一次条件更新，最多一行 | 成功时活动原单改为 completed 并清除未决错误，失败只写活动原单。过期原单只允许空响应接收首份成功结果。先判断原状态再为状态赋值，保留过期错误和软删除标记 |

三连接复验发现，活动更新未命中再补第二条 UPDATE 可能与另一写者交叉等待主键和
`uk_discovery_call`。改为一次写入，主动限定唯一索引，禁止先写未命中再另发补写。
重复回执不改变已记录事实，不推进父任务、不发表结果或再次发送。

独立到期扫描先提交时，活动更新不命中，迟到结果仍能附到原单。成功先取得行锁时，
过期扫描跳过或复查已完成状态。取消和旧租约仍可补原回执，不能借此推进新任务。
落库失败回滚，沿用同身份、同响应的已有有限落库保护。存储异常不授权重新调用模型。

[离线单测](../tests/test_discovery_model_sql.py)核对参数和分支。隔离 SQL 专项
`test_query_budgets_and_explain_with_unrelated_history` 在各表万条无关历史下核对投影、
租约和会话错配、首次成功、重复成功、过期补证、重复晚到与晚到失败。SELECT 留存
JSON 计划及实际执行树，UPDATE 留存 JSON 计划并由原行内容验证写入。
`test_competing_receipts_and_expiry_preserve_first_evidence` 验证两个成功写者与
到期扫描竞争，共 32 轮，隔离库每分钟上限临时设为 1000。上述均为待验要求。原脚本内置 `bd695421` 对照只用于历史记录。
本轮另按 `18b051f` 与待发版本同库同负载对照，记录 8/16 线程每轮 512 份请求、
吞吐与尾延时。它不能代替十万到达容量验收。

发布前按[部署清单](../docs/checklists/deployment.md)核对在途原请求、租约与配置备份。
本项无 DDL、迁移、新配置、Redis、前端、网关、报价或积分变动。统一发布媒体 Worker
和子进程共享代码，核对文件摘要、进程、健康、取消、失租恢复与原单唯一性。
回退使用已备份代码，保留现有任务、账本及历史证据，禁止清空未决请求或重发。

## 原版 V6 记录（仅历史证据）

审查范围：`shared/storyboards.py`、`shared/discovery_models.py`、`shared/generation_control.py`。前三份共享实现只读审查；发现审批事件逐卡SQL放大后，按root分工新增 `shared.db.approval_invalidated_events`，并仅替换 `generation_scope.sync` 末尾事件循环。所有 SQL 写入由测试创建的 `xiaobai_claim_check_*` 隔离库承担，测试结束删除自己创建的库；生产库、用户资产和付费供应商未写入。

## 本次源项目同步后的变化

下方 V6 表保留当时的对照数。当前基线由 `tests/check_v6_sql_budget.py` 按实际事务
计数，其他测试覆盖个人 Profile、剧本和解析引用分支。默认创建路径未带这些可选引用。

| 步骤 | 当前业务 SQL 条数 | 增量及边界 |
|---|---:|---|
| 分镜创建预检 / 预留 | 7 / 14 | 分镜、视频各增加策略和会话选择两次点查。取消重复读取策略，修改前实测 8 / 15。预留仍独立复核预检值 |
| 分镜启动 / 响应检查点 / 发布 | 3 / 2 / 8 | 原任务与原修订 |
| 视频解析首次申请 / 回执 | 12 / 2 | 对比普通发现调用增加视频解析模型许可校验和原 job 的步骤占位写入，旧测试必须冻结输入与步骤 |
| 图片单次补位检查 / 首次停止 | 1 / 2 | 仅在有空位且还有候选时触发，首次停止缓存有界原请求，后续检查零查询。可比旧调度多检查，等待 Future 时不轮询 SQL |
| 复用已落地 Take 时检查其他已受理请求 | 2 | 同一事务按租约查 job 和批查三个准确请求键。原逻辑逐档三次事务各两条，还会重复查已完成任务。另有已受理档位才进入原查单流程 |

隔离 MySQL 各历史表一万行，`EXPLAIN ANALYZE` 与 JSON 计划通过。复用检查走
`uk_provider_request(job_id,request_key)` 的 range，估计扫描 3 行。回滚、独立连接可见性、
八连接争用、移除模型、同负载 ABBA 和图片/视频原回执核查均通过。ABBA 只测发现模型
SQL，对图片生成耗时不作推断。回滚可用上版应用读取同一账本，无 DDL 或队列迁移。

## 查询预算与锁序（执行前确定，隔离计数复核）

下表是完整业务步骤显式发出的 SQL 条数，不隐藏 `db.event` 的三条查询。每次 `db.tx`/连接另有现存的维护屏障单行查询、连接会话初始化及提交/回滚；这些属于共同基础成本，未算进表内“业务 SQL”。计数不是网络往返总数。

| 操作 | 业务 SQL / 事务 | 必要表与读取上界 | 锁序 |
|---|---:|---|---|
| storyboard prepare(create) | 3 / 1；附件+1 | conversation、实际input turn各1，原operation至多1；附件一次IN批查至多4 | conversation X；turn/operation普通读 |
| prepare(reply/revise) | 4 / 1；重复请求3 | 上述+准确task1 | conversation X |
| prepare(get) | 3 / 1；中断恢复最多7 | task准确1、原revision operation1；必要时原director模型request1；CAS更新operation/task | conversation→原operation→task；同conversation写者已串行 |
| reserve(create) | 10 / 1 | 会话任务列表最多配置limit（默认8、最大32）；其余单行；含event3 | conversation→新task→新operation→event |
| reserve(reply/revise) | 9 / 1 | task与operation各1，无列表 | conversation→task→operation→event |
| started | 3 / 1 | parent/input1+1，原operation更新1 | conversation→operation |
| publish | 8 / 1 | parent/input/task/operation各1，含event3 | conversation→task→operation→event |
| response_receipt | 2 / 1；已相同checkpoint1 | 原task+revision+原lease，锁读model_request_id/response_ref后只写同一行 | operation；不反锁parent |
| receipt / fail | 1 / 1；fail最多4 / 2 | 原operation1，fail另开事务fence父+input并CAS task | 原operation事务先结束；再conversation→task |
| recover_result | 8 / 1 | 原task+revision+结果引用一致性；含event3 | conversation→task；operation读；event |
| discovery reserve | 10 / 1；已有同请求4 | 原job定位1、conversation1、job1、attempt≤5、原started_at1、global门闩、pending≤2I、rate≤R | conversation→job→原attempt→global resource→新attempt |
| discovery invoke完整成功 | 13 / 3 | kind识别1+reserve10+receipt2；均原身份 | receipt独立事务，不推进job |
| generation observe | 1 / 1 | 原job唯一索引1 | 无新增行锁 |
| 首次cancel/recovery/stop_new | 2 / 1 | job1+原provider attempts≤301；合法上界100目标×3路由=300 | 普通读，依靠provider提交fence约束新增副作用 |
| 后续已停止wave | 0 | 复用原身份快照 | 无SQL |

无跨业务 JOIN、逐镜/逐候选回源、深 OFFSET 或无界业务列表。attachment ID在进入SQL前限制4，generation snapshot一次取完整有界集合，后续波次不读库。`storyboard_tasks` 完成也消耗会话任务数，步骤失败不退预算，避免重复尝试绕过上界。

`discovery reserve` 首次job读用于取得conversation锁顺序，第二次带lease锁读用于准入；原started_at单行查询提供MySQL时间基准，不能以本机重新计时替代。`invoke`额外kind读和`db.event`重新读取已锁conversation是复用现有公共契约的固定成本，不按分段/候选增幅。优化这些公共接口需要全调用方一致性审查，本次没有用跨表联查替代。

`prepare`中断恢复可能operation→task，publish是task→operation，但两者已持有相同conversation X锁，不能在同父下并发倒序；独立receipt/checkpoint只持有operation，不再申请task/conversation。原模型回执可先于任务发布单独提交，旧租约不得推进新父任务。`discovery`全局门闩之前锁原job/attempt；全局pending/rate是READ COMMITTED普通有界读，不获取其他job行锁；receipt仅原attempt，不反向取门闩。

## 逐类SQL访问路径

完整 SQL、参数化文本、JSON EXPLAIN与实际 `EXPLAIN ANALYZE` 树保存在私有 `.data/source-migration/v6-sql-review.json`。以下覆盖新增函数所有查询族；相同索引的不同投影/CAS状态条件合并展示，不表示只验证一次成功逻辑。

| 查询族 | 预期/实测索引及key parts | 最坏业务读取/写入 | 说明 |
|---|---|---:|---|
| conversation fence/event seq/update | uk_conversation_id(id) | 1 | SELECT const，UPDATE range；父权限/lease同一准确行 |
| consumed turn | uk_turn_id(id) | 1 | 额外conversation/is_deleted/status在该行核验 |
| 附件批查 | assets业务ID唯一键 | 4 | prepare仅create需要；不逐图SQL |
| storyboard重复请求 | uk_storyboard_operation(input_id,call_key) | 1 | conversation/is_deleted额外fence |
| storyboard准确版本读、started/receipt/checkpoint/publish CAS | uk_storyboard_revision(task_id,revision) | 1 | lease/state过滤；checkpoint在同事务内锁读后写 |
| storyboard任务准确读、预算/状态更新 | uk_storyboard_task(task_id) | 1 | revision/status/is_deleted fence |
| 会话task限额 | idx_storyboard_conversation(conversation_id,is_deleted,id) | 默认8/最大32 | covering ref，索引顺序满足ORDER BY id，LIMIT提前停止 |
| 原director模型完成事实 | director_model_requests(request_id唯一键) | 1 | 仅原started租约变化且没有response_ref时使用 |
| discovery job识别/期限/lease | uk_media_id(id) | 每条1 | const；不扫时间列，不改started_at |
| 原discovery attempt列表 | job前缀索引；本机选择uk_discovery_call(job_id,call_key) | 搜索≤3/分析≤4；防御读取上限4/5 | 优化器可对原job小集合排序；实际最多4，不能把全表历史带入 |
| discovery resource门闩 | uk_media_admission_resource(resource) | 1 | INSERT ON DUPLICATE KEY UPDATE直接获取X，避免共享锁升级死锁 |
| 全局未决占位 | idx_discovery_pending(state,id) | started I + unknown I；默认最多8、配置最大128 | 两个LIMIT子查询UNION ALL后COUNT；不是跨表JOIN |
| 分钟速率 | idx_discovery_rate(ctime,id) | R，默认12、配置最大1000 | range覆盖读后LIMIT；不用全表COUNT |
| 原discovery回执更新 | request唯一键/原job前缀索引 | 同job≤4行核验，写至多1 | `expired_unknown`只补证据；completed不会被晚失败覆盖 |
| conversation未决发现 | idx_discovery_conversation(conversation_id,state,id) | 返回1，状态范围有索引 | 包含保留归档请求；不读terminal历史 |
| generation wave fence | uk_media_id(id) | 1 | lease/期限/删除核验 |
| generation原身份快照 | uk_provider_request(job_id,request_key) | 至多301；合法最多300 | ORDER BY request_key，单批查询，回收只用原身份 |

每张核心表填入10,000条**无关历史**记录；另在目标范围放入8个storyboard任务、4个分析attempt、300个原provider attempt来检查真实边界。计划中基表访问均为const/ref/range，无基表ALL。MySQL对会话task的估算可能接近10,000（偏斜数据统计），因此同时记录实际执行树，不能只凭估计行数判定扫描量。pending/rate派生表名`bounded`显示ALL，遍历的是已LIMIT的有界临时集合，其底层真实表分别走state/ctime索引，不是全表扫描。

## 并发、回滚、旧事务和压力方法

`tests/check_v6_sql_budget.py` 在本机MySQL 8.0.46、READ COMMITTED执行：

- 8个独立连接同时保存不同原响应checkpoint，只能有1赢家；其余明确response conflict，不能覆盖原证据。
- 在storyboard预算/任务/操作写入后、event提交前注入异常，任务和operation全部回滚；模型意图写入后注入事务失败，账本不残留。
- 一个早已开始的事务先读到空response_ref，另一连接提交原checkpoint，旧事务下一次读可见新值。8个连接均先读空模型池，再竞争容量1，最终恰好1个受理；证明当前RC下旧读视图不导致超发。不得把数据库隔离改回REPEATABLE READ而不重新审查门闩后的普通读。
- generation首次fatal stop_new只执行两条SQL并缓存300个原身份；随后100次observe执行0SQL。外部迟到回收/取消A依赖B的行为仍由既有 `check_generation_cancellation` 验证，SQL快照测试不伪装完整供应商测试。

同负载对照固定DS基线commit `bd695421b99bf0a7a7a867eb21701185976fca56`，只从Git读取其 `shared/discovery_models.py` 在隔离进程中导入，不覆盖工作树。基线与候选使用相同512个job、历史数据、请求体、全局额度，8线程与16线程分别ABBA顺序。每轮512次reserve+receipt，每轮仅清理夹具自己job的attempt；无云/供应商调用。为测定SQL处理成本，隔离环境双方同设inflight16/rate1000，**不改变线上4/12限额**。共8轮4096次操作，这属于短SQL压力与固定操作成本对照，不是十万到达或长期稳态SLO验证。

分镜/生成控制是新增功能，没有同语义旧实现，不能拿空函数当“性能基线”。它们的证据为逐步SQL计数、满合法范围查询、跨连接checkpoint竞争和回滚；可比的旧/新功能压力仅对发现模型账本执行。

运行命令需先加载私有测试数据库凭证，以下不包含凭证：

```bash
TMPDIR=$PWD/.data/source-migration/tmp \
XIAOBAI_DB_HOST=127.0.0.1 XIAOBAI_DB_PORT=13307 \
XIAOBAI_REDIS_URL='' XIAOBAI_DATA=$PWD/.data/source-migration \
PYTHONPATH=.:tests:dsh-worker \
.venv/bin/python -m unittest check_v6_sql_budget
```

## 源executor/cli三方只读回顾

源范围固定 baseline `a52a3db0ad79e167b90c4afa1b42e69d6abe7988` → source `80c7105c79b6a9b68cd95278413183d276d0e36d`。当前DS新增代码一并读路径，未覆盖root正在修改的取消/恢复实现。

| 源变化 | 当前DS结论 |
|---|---|
| 图片并发、视频依赖波次/尾帧接续 | 已由有界池+generation DAG+精确Take/receipt实现；取消后禁新节点且原sibling回收 |
| L0技术检查、时长与Take记录 | `_execute_checked_video_shot → generation_tech_fields`已统一适配；无检查失败自动付费重试 |
| 提交前记录幂等身份、unknown不换路由 | DS provider_attempts在提交前预留，按原身份回收；不能复制源本地JSON重试模型替代SQL权威 |
| continuation强制ref2v | 当前在通用模态guard前已有明确处理，覆盖源新增逻辑 |
| CLI staging bible | 已迁入；source自由director-a2a入口由DSH持久分镜工具替代，不应另造调度入口 |
| storyboard_task_id传递 | 当前主工具验证task/revision/session并绑定确认；不应加入可绕过SQL权限的自由CLI task ID |
| 源动态CLI等待超时、长片20m | DS正式provider链将generate的--wait剥除并走受限task get/原身份poll，未机械复制不视为付费链路缺失；离线source runner仍不同 |
| 源移除裸UUID任务号推断 | 已移除裸UUID regex，只接受显式task身份；任务ID识别及原账本恢复专项通过，不把request/trace/idempotency当作task |
| execution_mode返回值 | 已补single/parallel/serial_chained的结果与进度字段，并通过批处理/接续集成回归 |

最后两项在只读审查后由root修复，集成证据为 `v6-integrated-revision-generation.log`；不增加查询或新供应商提交。SQL计划及并发边界仍以本报告前文的真实隔离验证为准。

## 结果与限制

最终运行数值在下方自动汇总。SQL计划、实际扫描、事务计数和竞争结果只能支持这里列出的操作与负载；未覆盖生产数据分布、远程数据库RTT、十万用户同时到达、多机服务整体吞吐或真实云响应。没有用10,000历史记录或配置上限冒充十万并发验证。


## 审批整批失效补充审查与修正

`generation_scope.sync(..., invalidate_all=False)` 的新参数保留不变。整批分镜replacement传True，复用原查询只读pending/approved，同一批UPDATE失效；consumed不在选择范围，保留原scope、已消费任务及素材授权。原循环每卡调用`db.event`有3条SQL，64卡为192条、配置最大1000卡为3000条；此既存放大在整批replacement下会集中触发，因此实际修复，而非只写“参数未增加SQL”。

新增专用 `db.approval_invalidated_events`，不泛化其他事件：输入最多APPROVAL_ACTIVE_LIMIT、必须准确32位ID且无重复；空集合0SQL；持有原conversation锁后1次锁读next_seq/数据库毫秒时间，1次更新next_seq增加批量长度，1次参数化executemany INSERT写每卡事件。默认64卡/配置最大1000卡均固定3条业务SQL。序号连续，保留kind、turn_id=None、approval ref_type、准确ref_id、at、root_turn_id/root_queued_at以及id/status；不复制其他日志上下文，不改latest_media_seq、不stage priority活动。changed_conversations只在正常事务提交后唤醒SSE。

无素材引用分支的sync从原3+3N降为固定6条；含调用者parent fence共7条。素材释放沿已有release_approvals批量查询/更新，consumed引用不被释放；usage计数的executemany UPDATE仍按有界准确版本执行，未把这部分既有写入计为“一条SQL”，此修正也未改素材计数契约。新helper只增加conversation唯一键读/更新与新event行插入，没有额外表、JOIN或查询环。

`tests/check_v6_approval_events.py` 5项隔离测试通过（5.121秒）：1000事件真实驱动发送3 SQL；64批准卡+1 consumed的replacement含parent fence共7 SQL；事务中断序号/事件全回滚且无唤醒；提交唤醒时独立连接已可读64事件；8连接普通与批量事件竞争，68个序号无缺口/重号且各批连续；非法/空批启动前拒绝/零SQL；priority stage不调用、提交publish仅为空投影。parent新增的素材引用/失效回滚测试继续单独回归。

最终SQL审查：4项全部通过，34.129秒；MySQL 8.0.46 / READ COMMITTED。满合法范围实际执行读取task 8行、模型attempt 4行、provider snapshot 300行，100次停止后observe为0SQL。所有基表计划为const/ref/range。

| 并发线程 | 版本 | 两轮吞吐（次/秒） | 两轮p95（毫秒） | 总操作/错误 |
|---:|---|---|---|---|
| 8 | baseline | 338.02 / 347.04 | 29.1 / 28.07 | 1024 / 0 |
| 8 | candidate | 359.68 / 350.58 | 26.18 / 27.31 | 1024 / 0 |
| 16 | baseline | 350.47 / 344.32 | 52.95 / 53.16 | 1024 / 0 |
| 16 | candidate | 342.4 / 347.45 | 52.88 / 51.69 | 1024 / 0 |

8线程候选吞吐略高，16线程候选约与基线相同，p95相近；这些短采样不足以声明统计显著提升或生产SLO通过。业务SQL预算保持固定，未观察到随无关历史规模增长的扫描或查询放大。

私有证据：`.data/source-migration/v6-sql-review.json`（完整SQL/计划/实际扫描/基线hash/逐轮数值）、`v6-sql-review.log`（四项测试）、`v6-approval-events.log`（五项批量事件测试）、`v6-sql-scope-invalidation.log`（现有scope回归）。不得把私有日志或凭证提交Git。

批量事件集成后的既有 `check_generation_scope` 13项全部通过（13.272秒），包含root新增的整批失效、事务回滚、素材active/retained引用与consumed保留案例。合计本次SQL4项、批量事件5项、scope13项共22项通过；py_compile与git diff --check通过。

root已在本工作树随后修正裸UUID解析和execution_mode两个迁移遗漏，本子任务只读复核代码已存在；其专项功能验证由root集成记录提供。

## 最终逐条源码绑定复核

2026-12-15再次独立审查当前分镜、检索、取消波次、审批批量事件、生成范围、provider提交、导演原请求finish、search check_wave及沙箱commit_events，共57个 `scripts.inventory_sql` key。逐条记录绑定当前file/function/dependency SHA256，含预期索引、最坏行数、锁序、迟到/取消/回滚与保留语义；私有交付 `.data/source-migration/v6-final-sql-search/FINAL_SQL_REVIEW.v6_search.json`，由主集成脱敏写最终公共清单。源码、schema或配置再变须重新核对绑定，不能沿用旧批准标记。

50条SELECT/UPDATE均采集实际exact-key EXPLAIN；7条VALUES INSERT/upsert仅因没有源SELECT而精确标记计划不适用，未把此例外扩至查询。当前69项隔离生命周期回归通过（80.819秒），同时覆盖原请求/版本/租约、两连接竞争和回滚；计划观察器增加EXPLAIN，因此该次时长不作为性能基线。原同负载4096操作与旧事务RC证据仍保留前文原始结果，没有重新命名为本次容量通过。

补充数据包含同会话10000个其他asset、10000个其他discovery原请求及两张storyboard表各10000行：4张准确图的IN查询走uk_asset_id range、读取4；会话未决模型查找走idx_discovery_conversation range、实际返回1。storage_inventory report_only新增两表的PRIMARY逆序端点实读1，id键集范围LIMIT128实读128；完整JSON计划及实际执行树在私有 `actual-plans.json`。该离线盘点可逐批遍历全部引用，不删对象，不放宽线上列表边界，也不是十万用户并发证明。
