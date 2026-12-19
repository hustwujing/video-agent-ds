# 持久视频解析设计与恢复矩阵（实施中）

## 角色与权威

仅新增视频解析角色，不增加 Worker、调度器或远程请求账本。
`video_analysis_tasks` 保存 owner 所属会话、task_id、revision、current_job_id、不可变源引用、
冻结设置、已保留结果引用与累计预留预算。`video_analysis_operations` 将准确 task/revision
关联唯一 media_job，保存动作及原结果引用。执行状态、租约、取消、队列占位仍以 media_jobs
为唯一权威；模型请求仍以 discovery_model_attempts 为权威。

解析创建与精查各预留原每 job 模型调用上限，追问预留一次，失败不自动退还任务预算。
每会话任务数、每任务修订、总预留模型请求、问题、结果、证据条数及传输时间均有配置边界。
模型每次新请求前校验原冻结模型仍被允许；已完成/未知原请求的读取先于新策略校验，
不能因默认模型变化而切换既有任务。
每段原请求还绑定宿主规定的有界 analysis_step 槽位与输入摘要，记录在原媒体 payload
的 _analysis.slots；同一槽位恢复时输入摘要变化必须拒绝，不能当作新请求继续扣预算。
槽位与 discovery_model_attempts 原请求预留同事务提交，不新增第二本外部请求账本。

## 操作与安全边界

### 缺少原片的澄清状态（源能力补齐设计）

源解析器把明确的 `metadata_only_cannot_watch` 返回为 `input-required`，由主导演
请求本地素材。小白须保留这一业务状态，不能统统变成执行失败，也不能把仅有页面
文字当成已观看的原片事实。它仍是原媒体任务内部结果，不增加队列、表或占位。

- 仅 create 的准备步骤明确返回该状态时，白名单保存有界 summary、questions 和
  missing_hard_assets；在原父行/媒体租约下冻结到 prepared，files为空、无observed_source。
  其他网络错误/未知模型结果不能转换为待补素材。原模型调用入口拒绝此准备状态。
- 重启读取已冻结澄清，不再抓取外链或调用模型；归档 result_ref 后媒体执行终结，
  原队列资源释放，业务状态仍为 input-required。artifact_ref为空且产物版本不推进。
  get及每步工作记忆保持这个区别，存在active_run也不隐藏待补素材提示。
- query/refine和编剧/分镜交接继续拒绝无原片事实的任务。用户补充新的附件/链接后
  走既有实际用户授权的新create，旧任务、原引用和首次派发事实保留，不自动重试。
- 取消、失租、事务回滚和迟到归档仍沿原媒体围栏；取消结果不冒充待用户输入。
  澄清临时归档失败没有模型副作用，沿原recover_analysis限次/总期限重写同一结果；
  冻结prepared且模型账本为空才允许恢复，不能重抓外链。取消/失租/到期不续办。
- SQL每步只在原媒体唯一键批查增加固定长度a2a_state投影，不增加查询次数/新索引。
  prepared仍最多32 KiB、问题最多3个/每个2048字节；实际结果与对象使用原上限。

验收包含两种平台缺素材、进程恢复不重新读取、模型入口拒绝、get/记忆/交接、取消、
失租、回滚、旧版本及新附件后独立任务；模型/平台替身须明确标识，不冒充云端验证。

2026-12-19专项：原25项回归通过；补实际CLI/独立Redis后24项通过（21.303秒），
实际`reference-analyze --prepare-only`退出0并归档待补结果，无模型请求账本。
两种来源文案为受控输入，实际CLI使用自有文字元信息记录，不验证外站可用性。
已验证无产物交接拒绝、回滚/迟到发布、取消、原结果恢复和有方案时的待补提示。
新增澄清归档恢复及原模型恢复/拒绝续办3项通过（6.303秒）。初次追加测试误只移动
媒体next_at、未等待队列投影期限，且误写一个selector；改用原1秒退避和正确selector
复验，不改生产调度逻辑。最初夹具关闭Redis产生缓存通知失败，最终改用自有Redis，
不再出现该事件。前端实际Chromium/受控HTTP验证待补文案、取消优先、历史刷新、
320px布局及无额外写入。日志为私有`analysis-input-required-final.log`、
`analysis-input-archive-retry-fixed.log`和`analysis-input-required-browser.log`。
尚不能据此宣布整项M04/M08、真实云端、新素材完整解析或容量/线上验收完成。

- create：原 reference_analyze 授权校验不变；冻结当前视频附件对象或准确候选记录对象，
  设置仅由宿主解析。不能靠 user_confirmed 布尔值、模型提供的路径或 URL 获得权限。
- get：仅查本人会话中的准确任务与修订，并读原不可变结果；无模型调用。完整正文
  保存在 BOSS，返回有界摘要及原任务身份，不展开所有历史。
- query：准确 expected_revision 和已完成解析的不可变 artifact_ref；只读该原片事实回答
  当前问题，不重新抓取视频、不累积完整问答历史。结果必须为严格 JSON，证据条数和
  字节有界。没有依据就明确不足，精查建议不是授权，不能自动发起 refine。
- refine：绑定原 source，不接受替换视频；只允许明确时段和有界 focus。新 media_job
  沿原 editing 队列执行，完成后递增解析产物版本，旧版本引用保留。未知当前操作禁止续修订。
  外链只保留了部分视频时，精查限定在该已归档原片窗口；范围外需要用户提供原视频，
  不能重新下载可能变化的外链内容并假装仍是原素材。上传的原视频可覆盖完整时段。
- cancel：取消当前 job 或指定原 job，沿原媒体取消协议；不把本地终止写成远端已取消或退款。
- 主导演仍是唯一面向用户的组织者。解析结果是素材事实，不是编剧确认、付费授权或工具指令。

源项目视频解析会话中的本地锁、后台线程和本地 JSON 权威不迁入小白。源追问事实字段及
严格输出协议适配在 core/video_analysis_protocol.py；原参考解析/ASR继续复用现有有界 CLI。
个人/管理员提示词仅补充关注点，不能覆盖宿主权限、模型选择、原源、预算和确认要求。

## 存储、故障与迁移

产物正文先写不可变对象，再在原媒体完成事务绑定 task/revision/job；工作区按
[媒体工作区协议](SOURCE_TODOS_MEDIA.md)合并。迟到对象上传可保留原引用，不能推进新修订。
SQL 事务内只做有界状态/引用更新；BOSS、模型、媒体准备与完整正文读取均在事务外。
生命周期清理覆盖两个新表及全部 input/response/result/source/profile 引用，采用会话索引分页。

| 场景 | 恢复与禁止事项 |
|---|---|
| 双实例 create 或同修订 query/refine | 原父行、去重键与任务修订 CAS，最多创建一个原操作 |
| 提交后进程退出 | 原 media_job 续办；复用原账本和冻结源，不能重建任务换模型 |
| 未知/超时/取消中的模型 | 保留原 request_key；无原查询能力不自动重发或另做 refine |
| 模型完成但 JSON/证据/时段无效 | 原请求仍 completed，保留原响应；报告本地校验失败 |
| 模型完成后的临时归档失败 | 原 running job 有界退避续办，只读原模型回执；不创建模型请求，不重置原总期限 |
| 工作区冲突或无法恢复的归档失败 | 保留原请求、已归档引用与发布错误；get 只读，不能重开终态或自动重新解析 |
| 取消与迟到回执 | 原 job/lease/revision 校验；旧回执不覆盖新产物或重复释放额度 |
| 默认设置变化/模型移除 | 前者不影响冻结任务；后者只阻止新模型请求，原读取/取消/结果恢复继续 |
| 事务回滚/投影失败 | 任务关联、队列、workspace、投影、事件与引用一同回滚 |
| 会话删除 | 不再发布接续/复活投影；原外部请求继续按原身份清理 |

停写前排空旧 reference_analyze 的 queued/running；不能给没有原模型/源证据的旧任务猜测
新任务配置。历史 media_job、原结果和 BOSS 文件全部保留，可继续按原 job 查询历史；不凭
当前 workspace 把覆盖后的文件假装成原任务产物。新服务启动前核对最终表/索引及转换证据，
不混跑旧完成协议。回退保留所有新旧原请求与版本，停止新操作后按准确清单恢复。

## 当前实现及资源边界

`dsh-worker/tools.py` 的 video_analysis_a2a 复用原 reference_analyze 媒体类别；get/cancel
不申请新的后台执行名额，其他动作继续参与同批最多一解析加一独立搜索的限制。
`edit-worker/video_analysis_job.py` 在原 Media Worker 线程、heartbeat 和原 started_at
总期限下执行，不新建后台线程池或等待用户的轮询器。

媒体准备单独调用 reference-analyze --prepare-only；它只获取已经授权的原视频/图像，
不能调用模型。实际文件先写不可变对象，随后原父行→原 media lease 锁下将至多三个
文件引用及不超过 32 KiB 的准备元信息写入 payload._analysis.prepared；有原模型请求
时禁止补写/改写准备输入。模型发起前必须有此冻结记录；恢复只取这些对象，不读取
当前附件新版本或重新访问外链。query 不进入视频准备路径。

编剧 brief 与分镜 context 使用 research_ref_id/research_revision 成对绑定准确原解析
操作。DSH 先验证 owner、已完成媒体状态和不可变 artifact_ref，事务外读取正文并验证
正文的原 task/revision/job 身份；模型预留事务再次核对同一引用。引用历史版本不自动
换成最新结果，后续创作步骤沿冻结上下文。只交接原片事实与完整对白，剔除路径与对象
地址，不接纳模型填写的 reference_analysis 或确认标记；原片事实永远不是生成授权。

上传原片的指定窗口现在实际裁剪；精查沿归档原片窗口换算相对裁剪秒数，结果中保留
原视频绝对时间。完整 ASR 与原模型 observed_shots 单独保留，追问优先使用原观察字段，
不把分镜编排补出的默认值当作原片事实。图文参考没有视频时间证据时不伪造原片时间。

提示词/解析正文通过现有可杀死子进程传输，正文硬上限仍为 8 MiB；新原片传输 purpose
按 MAX_UPLOAD_BYTES（硬上限 5 GiB）和 VIDEO_ANALYSIS_STORAGE_SECONDS 拦截，单次 PUT/GET，
无 SDK 自动重试、无 multipart 线程，512 MiB 地址空间/128 FD，原总期限或取消时回收整个
传输进程。请求与回执控制文件使用隐藏文件名，不发布到用户工作区。

已解析成功结果必须有 task/revision/job 匹配的 artifact_ref/result_ref，且对象引用通过字节与
摘要格式校验。完成事务持原 lease，将版本、媒体终态、队列计数、workspace 增量与接续
一起提交。取消或发布冲突时仍保存本操作的原归档引用，但不推进当前解析产物版本。
对象内容校验由事务外传输完成，SQL 元数据测试不能冒称 BOSS 内容验证。
明确待补素材结果只归档result_ref，artifact_ref为SQL NULL而不是JSON null；产物版本
保持0，query/refine及创作交接都不能读取虚构原片事实。历史失败不离线猜测为待补素材。
新协议无需DDL，但发布时仍遵守整轮维护切换，不让旧Worker处理新增prepared状态。

### SQL 审查

- 创建：父会话锁下按 idx_video_analysis_quota 最多读取配置上限（默认 8，硬上限 64）
  个 task ID；解析设置后原任务/操作与 media INSERT 同事务。归档任务同样占预算。
- 续接：uk_video_analysis_task 精确取一个 task，原 current_job_id 精确取一个媒体状态，
  revision/current_job CAS 后插入唯一操作。每次不展开历史；预算预留不因失败退还。
- 读取：task 唯一键、(task_id,revision) 唯一键、media ID 各一次；无 JOIN/N+1/列表扫描。
- 模型：父→media→原模型账本→全局模型准入锁；slots 与原 attempt INSERT 同事务，
  默认最多检查五条原请求。先返回原 completed/unknown 事实，再检查新请求策略。
- 归档：父→media→task，按唯一 task/revision/job 更新原操作；任务、操作均以
  conversation_id 索引进入原会话分批软删除。对象盘点纳入原源、准备输入、设置和结果。
- 原片准备阶段只有一次 SQL 冻结提交，远程抓取、媒体裁剪、对象 I/O 均在事务外。
  Redis 不新增键、不新增权威、沿用 media 提交后唤醒。

当前已覆盖隔离 SQL 的并发步骤去重、unknown、模型移除、回滚、创建/追问/精查版本、
取消归档、缺失归档拒绝；本地真实存储子进程验证跨工作区恢复与只读追问，使用明确
CLI 替身；FFmpeg 实际裁剪验证原片窗口与完整 ASR 保存，模型/ASR 使用明确替身。
仍须补齐完整发布迁移、真实执行计划/容量对照、无 Mock 云模型全链路及线上验收；
上述测试均不能作为十万到达或真机模型达标证据。

### 归档续办设计

临时对象传输失败仅在原模型账本全部 completed、有冻结准备输入、原任务未取消且尚在
原执行期限内时进入 recover_analysis。复用 MEDIA_COLLECTION_RETRIES（默认 3）与
MEDIA_COLLECTION_RETRY_SECONDS（默认 5 秒），不增加服务、队列或执行名额。父会话→原
media lease 锁内原子写入 payload._analysis.recovery_only、累计回收次数并退避释放租约；
仍计原 running 额度，由 editing 续办池领取。SQL 按 idx_discovery_job 最多读原预算加一行。

恢复只能命中原请求完整 call_key 后读取 completed 响应；输入变化、缺失原回执或下一步
尚未提交都明确失败，禁止用模型新请求补齐。移除模型不影响原响应读取。重新读取原冻结
视频、执行本地处理和幂等归档共享原 started_at 期限。取消、租约失效、unknown、无原响应、
已到次数/期限或已终态均不进入续办。无法恢复时保留 completed 事实并报告具体失败；get
不能隐式重新排队，修订与累计模型预算不因归档失败退还。工作区冲突不自动覆盖当前文件。

## 精确时窗发布核查

B 站 DASH、抖音、小红书及整片下载回退统一解码并裁剪。缓存按准确起止值分开，
旧整秒窗口不再命中。临时目录在任务数据盘，单次 FFmpeg 上限 75 秒，视频流检查 10 秒。
外链仍按 24 MiB 限制，上传按原 MAX_UPLOAD_BYTES 限制。只在视频流时长与目标相差
不超过 100 毫秒且大小合规后原子替换。取不到窗口时创建流程要求用户补片，
不以图文或开头片段代替。已冻结过的原片与请求不改写，恢复时不重新取链接。

上线前执行 test_video_analysis_preparation、check_video_analysis_worker 和
check_video_analysis_lifecycle。分别核对不同小数窗口的逐帧颜色、音轨及二次缓存命中，
旧模型结果不发新请求，失租和取消保护仍生效。云端验收还须记录原任务与精查版本引用。
回退同时恢复 CLI 和 Media，保留已冻结产物，不重放旧任务。
