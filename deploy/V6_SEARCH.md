# V6 搜索、下载与参考分析迁移

固定源 `80c7105c79b6a9b68cd95278413183d276d0e36d`，三方基线 `a52a3db0ad79e167b90c4afa1b42e69d6abe7988`。迁入关键词主体相关性过滤、直接图片候选预取/复用、完整 WBI 元数据复用、图片并行下载/内容去重、网站图片与视频封面补充、图片视觉域标签、受限本地缓存、预览流优先与图片降级、长视频完整分段及 ASR 时间窗映射。保留 DS Linux FFmpeg 预览、服务端边界、共享网关、权限与原账本。

## 设计与恢复矩阵

- `reference_discover/image_search` 继续 discovery 队列，`reference_analyze` 继续 editing 队列；没有新增任务或队列。DSH 提交、Worker 租约、用户确认和原媒体结果发布围栏不变。
- MySQL `discovery_model_attempts` 持久化每个原模型请求；owner/conversation/job/lease 继续由原 media 事务验证。参考分析以 `reference_analysis` 区分原搜索调用，仍用同一全局在途、速率和过期回收入口。
- 搜索+筛选仍总计最多 3 次、每次最多 4096 输出 token。参考分析完整覆盖最多 4 个连续片段，每段一次、每次 4096 token；`REFERENCE_ANALYSIS_MODEL_CALL_LIMIT` 默认 4，配置更小时在提交前明确拒绝无法完整覆盖的视频，不截尾。
- Source 的 speculative 模型备用提交不迁入运行协议：只并行直接检索与主模型；主模型明确成功但没有相关结果后，才有一次有界广域检索。unknown/取消/失租禁止触发备用模型。
- 所有本地并发经 `SearchPool`，最多 2 个工作线程，嵌套执行串行，独立复制 ContextVar（诊断/原身份）。退出 wait=True，已运行 sibling 有界收尾；未启动 future 在异常退出取消。无 wait=False 游离写入。
- 分段转码可并行，模型发送以本进程锁串行。原账本没有执行批次身份，不能安全地把 started 当作同轮兄弟放行；保持 started/unknown/expired_unknown 禁止新请求。进程退出后原身份不会被新分段覆盖。
- 每个 wave 前一条主键查询检查取消、原 lease、期限；模型发送前仍由 reserve 锁事务再次校验取消。取消后 B 即使完成也不能提交依赖 A。已受理请求仍可 receipt 原 request_key，但不发布取消父任务结果。

| 边界 | 保存与恢复 |
| --- | --- |
| 明确未提交/拒绝 | 原结构化错误；保留旧预算和授权；不凭超时推断未受理 |
| started/unknown | 保存原 request_key；禁止改路由和再次模型调用；原迟到 receipt 或现有 expiry 收敛 |
| 模型完成 | 原有界完整 response；重复输入复用，取消检查先于任何接续 |
| 解析/转码失败 | 不重发已完成模型；完整分段任一缺失明确失败，不冒充完整覆盖 |
| ASR 缺包/缺模型/失败 | 公开 `asr_error` 保留 code/phase/retryable/side_effect_state，进度说明仅分析画面；Cancelled/LeaseLost 直接传播 |
| 本地取消/租约过期 | 不启动新 wave/模型，原 sibling 返回只结算自己的请求；不宣称远端退款 |

## SQL、资源与发布审查

新增 wave 查询仅 `media_jobs.id` 唯一索引、单行、无锁读取，事务外才执行远程操作。reserve 沿用会话→任务→账本→全局资源锁序；唯一差异为参考分析有界读取最多 5 行（原搜索 4 行）。无 JOIN、全表扫描、Redis 新键或按候选逐行查库。原账本的全局有界在途/一分钟计数不扩容、不分裂。

图片候选最多 64，结果最多 8，单图 8 MiB、16M 像素；缓存索引继续 4 MiB/2048 条。WBI 派生缓存放在当前私有 RUNS_ROOT，最多 4096 字节读取并检查 TTL、键长度、符号链接；不是业务权威。HTTP 继续 DS 受限传输，分段 FFmpeg 墙钟 45 秒、编码单线程；每段临时文件随任务作用域回收。模型全局限制由原 SQL 账本执行，原发现/编辑队列准入未改。

无业务数据转换或表形状变更；仅新增合法 kind 值及配置/注释。必须部署同一最终版本的 Worker、CLI、共享账本和配置，停服方案由主迁移执行；历史/素材/Take/授权/原请求不重写。不能回退旧代码再重放新分析记录。

## 验证证据与缺口

2026-12-15 本工作树隔离执行：

- `tests/test_v6_search_migration.py`：10 项通过。真实 Python 线程、ContextVar、兄弟收尾、unknown 单提交、取消后禁止后续节点、完整四段覆盖、预取复用、ASR 错误/取消；包括真实 FFmpeg/ffprobe 切片时间/FPS/尺寸。模型与外站使用注入对象，不是云端通过。
- `tests/check_v6_search_models.py` + `tests/check_v4_discovery_models.py`：隔离 MySQL 共 14 项通过。四段预算、跨连接同段争抢、完成结果复用、未知/取消/迟到回执、原搜索预算与恢复回归；每项创建并清理独立库，未写生产数据。
- `tests/test_v4_discovery_diagnostics.py` + `tests/test_v4_discovery_contract.py`：17 项通过，原字节/像素/参数和私有错误证据边界保留。
- 原 `test_web_research_and_url_parse.py` 全量尝试未通过：迁移中的 catalog 明确声明文件缺失使若干用例在初始化失败；旧 XHS fixture 声称不应抓取、但当前路径会解析页面，需随完整迁移更新验收基线。未将这些失败当通过。

未执行真实云模型/外站抓取、付费请求或十万用户混合到达压测。独立线程与隔离 SQL 证明不等于集群吞吐认证；主集成发布仍需 manifest、实际工具路径/过程日志、原任务恢复及同负载容量证据。父 Worker 在取消中断 CLI 时可能失去同步模型正文，原 started 保留未决事实并由现有 expiry 收敛，不能宣称该远端已经停止。

最终期限审查：`reference_analyze` 使用 `REFERENCE_ANALYSIS_TIMEOUT_SECONDS` 默认900秒，检索仍120秒。SearchPool 的原唯一键单行查询按任务kind比较原started_at；账本预留的原期限查询返回剩余时间，经ContextVar传到原网关请求，传输timeout不超过原任务剩余期限。不增加SQL、不刷新started_at、不产生新job或模型身份。新增隔离SQL案例验证180秒的参考分析仍可提交且剩余约720秒、901秒拒绝新段、普通检索180秒仍拒绝。最终新/旧账本16项加搜索10项共26项通过（`search-final-tests.log`），无真实云请求。
## 最终参考令牌与点击授权补验

源候选曾把 `video_candidates[].ref_token` 设为裸 `ref_id`；DS 卡片解析只兼容其中三类裸值，而持久点击授权要求 `research_ref:<id>`，导致照工具返回值展示后仍不能分析。现生产者统一输出 `research_ref:<id>`；消费者删除裸格式分支，Bilibili、抖音、小红书、Opus 和 URL 候选共用最终协议。`reference_analyze.ref_id` 仍是候选业务 ID，不能把任意字符串正规化成用户授权。

`tests/check_v6_reference_tokens.py` 使用实际本地候选记录、真实 gate 解析和 source 冻结、隔离 MySQL 卡片/点击回执/turn 领取/媒体准入：五类令牌可解析，裸值和缺记录拒绝；仅被点击的准确候选入队，未选中引用、其他 owner、错误 turn、删除回执均拒绝，重复点击只有一个分析任务。它未调用外站、云模型或生产 SQL，不是浏览器/云端全链路验收。与搜索专项合计11项通过，私有日志 `v6-reference-token-tests.log`。线上存量待用卡片如含裸令牌，维护迁移必须明确失效并重新展示最终令牌，不把旧裸值回执转换成新授权；已受理原任务继续沿原身份对账。

原 SQL 参考授权和实际 CLI/对象预览再回归12项通过（`v6-reference-token-preview-regression.log`）；共23项，没有放宽授权条件或增加SQL查询。运行代码只改候选token字段和删除裸值兼容分支。


### 最终令牌用例过程采集

`check_v6_reference_tokens.ReferenceTokens` 接 `DirectToolEvidence`，实际记录持久 interaction.decide 与 media.submit 两次调用，并从原 SQL 作业核对 conversation/turn/ref_id、重复点击同回执及仅1个分析作业。新增研究选择围栏后，夹具先以真实 reference_discover 作业身份登记 research_selection 投影，再创建卡并点击；不以任意正规化 token 代替授权。仅 owned SQL/本地源记录，没有下载、模型或生产写入。独立 runner 执行日志/工具路径审查；过程结果不会被最终 queued 状态替代。

### 同池后续节点取消围栏

最终复核发现：只在 SearchPool 构造时检查取消，无法阻止同池 B 返回后才提交的 A。现 `submit/submit_many` 保存已受理 Future；当观察到新的已完成 Future，下一次提交先执行原 `check_wave`，再准入新依赖波次。B 的 result/done 很快返回、多个 B 同时完成、仍有 sibling 运行时均适用。独立批次用 submit_many 一次准入，避免每候选查询；原64个节点/池、2线程边界不变。原节点身份/Future 不变，已受理 sibling 仍 wait=True 有界收尾；取消不重新提交模型、改变路由或宣称远端取消。

followup 详情的直接调用改经同池提交；模型解析后的 canonical-title 补搜、复用已返回模型结果后的原生补搜也在新阶段前复核。嵌套池构造保留原围栏，Cancelled/LeaseLost 不属于普通来源降级的捕获类型。

查询预算是每个真正展开的依赖波次1条原media唯一键单行查询，无新SQL文本、索引、锁或轮询器。一个64节点独立批次实测仅1条；两批依赖实测2条；实际 discover→followup→detail 取消路径3条且detail启动0次。每池原节点总上限64，因此串行扩展最坏64次波次检查，不是每个候选无条件新增一次查询。模型发送仍通过原持久reserve事务；HTTP不占SQL事务。

`check_v6_search_cancel.SearchWaveCancellation` 6项经统一过程验收全部通过（7.194秒），含真实 loopback HTTP 阻塞B、SQL取消、原 sibling 回收、快速完成/失租、多B共享波次、嵌套传播、64节点查询预算及真实discover followup编排。最后一项使用明确注入的已返回stage1元数据来隔离云模型，不冒充真实模型结果；实际后续线程和SQL围栏执行。私有报告 `check_v6_search_cancel-process.json`；错误规则 `tests/v6_final_guard_policies.py`。另搜索/图片/诊断/参数48项回归通过（3.992秒，`v6-search-guard-regression.log`）。初次测试误按研究选择组12条而不是搜索池64条断言的失败日志 `v6-search-cancel.log` 保留；实现没有放宽上限。此次不含云端、生产写入或新增容量认证。
