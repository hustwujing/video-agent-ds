# V4 适配边界与数据库审查

版本范围补充：本文历史安装入口只完成基础/V4阶段，不证明当前V6运行ready。不得重放新建库ready种子代替升级；当前分阶段规则与原列保护见 [V6历史迁移修复](V6_HISTORICAL_MIGRATION.md)。

状态：发布前审查；容量和正式迁移结论以最终发布记录为准。源提交固定为 `0921a6cb72ae0aa3895271aa340f380c3327aeb6`，线上回退代码为 `e670c8aa0e36971b578de26f5a91d48cf94bf2b7`。V3 标签保留不动。

## 源能力到分布式实现

| 源能力 | 本项目入口与执行 | 保留／调整及验证 |
| --- | --- | --- |
| 纯搜图、用途与站点路由 | `image_search` → discovery Worker → `core.image_search` | 6 类图片用途、站点偏好、页数、去重及排除令牌；候选最多 64、结果最多 8、HTTP 并发 2；源单测和边界测试 |
| 参考发现、视频候选 | `reference_discover` → discovery；`reference_analyze` → editing | 沿用候选 SQL 身份；用户卡片的持久回执可授权所选视频分析，模型布尔值不能授权；SQL 与真实 CLI 测试 |
| 多媒体确认门 | `ask_user`、`core.gate_resolver`、`interaction_gates` | 源文件式确认门改为 SQL 权威；图片、视频、文字、剧本和任意附件；实际素材解析与权限测试 |
| 换批与单项刷新 | 原卡片 revision → 原 turn → 原 discovery job → 接续 turn | SQL 原身份交接，不能凭模型传入任意 lineage；失败、取消、过期、旧回执和重复响应测试 |
| 独立剧本与修改 | `build_default_script_doc`、受限 `script_edits`、`creative_plans` | 用户可读剧本由实际编译器产生；确认绑定内容及版本；编辑重新确认，付费授权仍独立；实际 SQL／对象／CLI 测试 |
| 历史恢复与预览 | API 当前快照、冻结对象、原 revision URL | 真实登录、GET／HEAD／Range、跨账号拒绝、刷新和 SSE 恢复；一个浏览器工作流覆盖 6 条路径，不冒充 6 次付费供应商端到端测试 |
| 图片缓存与拼图 | 有界索引、完整内容摘要、Linux FFmpeg | 元信息可独立恢复、缺本地缓存不删除原条目；拼图实际绘制标签，进程和总期限受控 |
| 沙箱执行与附件 | 既有 `run_sandbox_task` / sandbox Agent | 不恢复源 `run_edit_script`；任意类型附件、环境能力清单和 Agent 主动通报继续保留 |
| 模板与旧方案 | 既有精确版本素材引用、V4 离线回填 | 本次源提交未修改模板；不按系统版本号转换模板。已知 V1 历史方案保留原字节，不补造确认；未知／损坏数据阻止迁移完成 |

## SQL 逐入口审查

所有下列写路径使用现有连接／事务时限，远程解析、模型和对象存储均在事务外。在线读不使用跨业务 JOIN、OFFSET 或全表计数。普通提交仍先经过 API submit 预算，再取得 SQL 连接；同类型实例按集群预算向下均分。

| 文件／函数与 SQL | 索引、最坏结果量 | 锁、并发与失败行为 |
| --- | --- | --- |
| `interactions.create`：原 turn／conversation fence、去重读、活动卡片读、INSERT／刷新 UPDATE | 原会话唯一键、`uk_interaction_dedupe`、`idx_interaction_active`；活动卡片最多读 2 行以验证唯一不变量 | 会话锁在先；最多修改旧卡和新卡。workspace 摘要变化或原租约失效拒绝；素材引用和事件同事务 |
| `_read`、`_terminal`：单卡读取／终态更新 | `uk_interaction_gate`，1 行；会话归属再次校验 | 调用方持有会话锁后锁卡片；保留原数据，释放活动素材引用，晚到刷新不能复活 |
| `respond`：归属、回执、卡片、附件、接续、状态、回执 INSERT | 会话唯一键、`uk_interaction_receipt`、`uk_interaction_gate`、资产唯一键；回执 1、卡片 1、附件最多 8 | 同请求同内容返回原结果，冲突拒绝；确认、配额触发器、接续、引用继承及事件原子提交，容量拒绝整体回滚 |
| `_refreshing`／`bind_refresh_job`／`refresh_result`／`transfer_refresh`／`finish_refresh_turn` | `idx_interaction_active`；最多 2 行；UPDATE 用单卡唯一键 | 调用方已锁会话；原 turn/job/revision 验证后才交接，终态失败关闭刷新；不重复提交搜索 |
| `selection_allows_reference`：原用户回执与当前卡片读取 | `uk_interaction_receipt`、`uk_interaction_gate`，各 1 行 | 校验 source、原 request、turn、revision 和所选 token，不能用任意选项或另一个账号的回执 |
| `expire_one`：到期候选、会话、原卡片重读与终态更新 | 强制 `idx_interaction_expiry(state,is_deleted,expires_at,id)`，1 行 | 候选读取不持锁；会话 `SKIP LOCKED` 后再重验卡片；每次处理一张，锁忙等待下轮，不在事务内等待远程操作 |
| `invalidate`：方案变更使旧卡失效 | `idx_interaction_active`，最多 2 行 | 已持会话锁；与方案更新同事务，不能确认旧剧本 |
| `page`：卡片历史 | 强制 `idx_interaction_page(conversation_id,is_deleted,id)`；主键游标，最多 21 行 | 只读、每页最多 20；避免优化器选择跨会话 PRIMARY 反向扫描 |
| `api.history`：本页交互快照、窗口外活跃卡 | 卡片唯一键批读不超过当前事件批次；活动索引最多 2 行 | 固定次数批读，禁止逐事件查询；事件和当前状态分开还原 |
| `interaction_media.assets`：选项素材归属 | 资产唯一键，最多 12 行 | 一次批读；冻结文件在事务外；`create` 再验 workspace／lease |
| `script_confirmation.sync/read/record_confirmation` | `uk_creative_plan(conversation_id,run_id)`，1 行 | 方案 commit 已持会话锁；修改清除旧确认，同版本不覆盖原确认；用户回复事务校验精确内容 hash |
| `discovery_models.reserve`：原 job、父会话、attempt、期限、预算与 INSERT | job／会话唯一键；`idx_discovery_job` 最多 4 行；pending 最多配置上限 4、rate 最多配置上限 12 | 会话→job→原 attempts→模型全局互斥行；新请求在持久 reserve 后才出网；重复键直接取排他锁，避免 INSERT IGNORE 升级死锁 |
| `discovery_models.receipt`：原回执结算 | `uk_discovery_request(job_id,request_key)`，1 行 | 仅 started/unknown 可结算，迟到只结算原请求容量；不修改父任务／租约／产物。unknown 不自动释放或重发 |
| `unresolved_for_conversation`：删除前未决检查 | 强制 `idx_discovery_conversation(conversation_id,state,id)`，最多 1 行 | 包含已归档未决请求；阻止删除完成，已失败父任务不等于供应商已结束 |
| 准入审计（已由后续独立调度替代） | 每类最多 100001 条活动权威、100002 条非零投影；类别生成索引，每条 SELECT 默认 2 秒 | [报告式对账](ADMISSION_AUDIT.md)：独立调度，只报 ERROR、不阻断、不修复；同类比较保持一个快照 |
| `media_queue`／`media.submit`／`db.enqueue`／六个 admission 触发器 | 沿用按类别、账号和原任务索引；新增 discovery 类别和 interaction 来源 | 原 owner 总额度不变；三类别各自运行预算；领取／完成／取消／回滚保持权威和投影一致 |
| `conversation_deletion`／`storage_inventory` | 新表删除沿用会话主键分页；离线引用盘点按 id 每批 64 | 业务软删除；盘点包含归档卡片和回执引用，始终 report_only；不删除用户对象 |
| `v4_schema` 启动检查 | 固定表名／索引／六个触发器，有界 information_schema 查询 | 任一结构或 protocol ready 状态不匹配拒绝启动，禁止混用 V3/V4 写协议 |
| `migrate_v4`／`backfill_v4_scripts` | 停写后按会话／主键分页；单 workspace 和计划元信息最多 16 MiB | 本机锁、数据库屏障与 advisory lock；DDL 隐式提交按 migrating 状态恢复；原 authority 摘要不变后才 ready |

## Redis 与资源生命周期

本次不新增 Redis 权威、键、TTL 或 Lua。交互接续调用既有 `db.enqueue`，搜索调用既有媒体入队；`db.tx` 先提交 SQL，再发布 ready、priority 与事件唤醒。失败回滚不发唤醒，丢通知沿用原 SQL 调度恢复。消息判级仍只读 Redis，交互提交不能触发无界回源。卡片、剧本同意和模型未决记录始终在 MySQL。

模型 reserve／receipt 不增加 Redis 往返；全局容量由 SQL 持久 ledger 控制。素材发现 Worker 两个实例使用同一 service 配置，默认集群执行 4、admission 4、poll 2，每实例向下均分；模型在途 4、每分钟 12、每任务最多 3 次。检索准备和 CLI 共用第一次 started_at 的 120 秒期限，取消与超时回收子进程组；不是只设置限额而不调用的配置。

## 已有证据与发布门槛

三张各有 5 万条历史记录的隔离 MySQL 表完成 7 条 EXPLAIN／EXPLAIN ANALYZE 检查：非零对账、到期卡、卡片页、单卡、模型未决、模型速率、删除阻断均使用预期索引，无全表扫描或 filesort。该证据仅说明访问路径，不等于十万并发用户验证。

6 个实际 Worker 进程竞争时，discovery 执行数限制为 2，同时两个 editing 任务正常领取；释放后下一条 discovery 进入。SQL 回归还覆盖租约过期、终态迟到、取消、归档未决、重复请求、迁移中断及恢复。

正式发布仍以完整回归、独立十万 HTTP 到达及同负载基线、正式备份与空库恢复、原 authority 摘要、实际配置和线上验证为门槛；本审查文档不替代这些执行结果。


部署权限补充：runtime_protocol_triggers 是无参数只读 definer 过程，固定读取本过程数据库的六个名称、最多七行。运行账号只增加该过程 EXECUTE；不得增加 TRIGGER/DDL。仅启动校验调用，取得真实定义后继续拒绝缺失/漂移。备份纳入原过程 DDL/definer，空库恢复验证目标库作用域；真实受限账号及跨库恢复专项验证，无运行期 Redis/队列/预算变更。正式迁移显式指定运行账号，恢复到其他目标库后显式设置该过程最小 EXECUTE。
