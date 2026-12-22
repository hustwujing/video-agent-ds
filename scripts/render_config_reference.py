"""Render the complete runtime option reference; missing explanations fail generation."""
from shared.runtime_config import GROUPS, OPTIONS

TEXT = '''
VIDEO_ANALYSIS_TASK_LIMIT|每会话最多保留8个视频解析任务；包含历史任务，不按实例放大或自动删除原结果。
VIDEO_ANALYSIS_REVISION_LIMIT|每个解析任务最多保留16次操作；追问、精查均绑定准确版本与原媒体任务。
VIDEO_ANALYSIS_MODEL_BUDGET|每个解析任务累计最多预留16次原模型请求；创建/精查预留分段上限，追问一次，失败不自动退还。
VIDEO_ANALYSIS_ARTIFACT_BYTES|单份不可变完整解析结果默认最多1MiB，硬上限8MiB；正文存对象，不随历史无界累积。
VIDEO_ANALYSIS_QUERY_BYTES|一次解析追问默认最多8192个UTF-8字节，不能通过拆字节或附加历史绕过边界。
VIDEO_ANALYSIS_QUERY_CONTEXT_BYTES|一次追问的原片事实与输入总计最多512KiB；超界明确拒绝，不无声截断证据。
VIDEO_ANALYSIS_QUERY_RESPONSE_BYTES|一次追问的可见响应默认最多64KiB；严格JSON校验失败不重发原模型请求。
VIDEO_ANALYSIS_EVIDENCE_LIMIT|一次追问最多8条有界证据；精查时段仅为建议，不自动调用或产生授权。
VIDEO_ANALYSIS_STORAGE_SECONDS|解析原输入/结果每次不可变对象传输默认30秒总墙钟；包含慢响应，取消或超时回收传输进程。
MEDIA_RESEARCH_PARALLEL_ENABLED|默认允许同会话一个视频解析与一个独立素材搜索并行；仍占原editing/discovery和账号总名额，关闭不影响原任务合并与取消。
MEDIA_WORKSPACE_MANIFEST_BYTES|研究任务不可变工作区基线、结果及合并清单各最多4MiB；硬上限8MiB，不允许无界复制历史目录。
MEDIA_WORKSPACE_WRITE_LIMIT|单个解析或搜索结果最多修改256个路径；逐路径校验原引用并原子更新文件投影，不覆盖并行任务的新文件。
CHILD_MODEL_STREAM_ENABLED|子 Agent 默认请求流式输出；同一次请求可解析服务端返回的 JSON，不为切协议重发。
CHILD_MODEL_STREAM_EVENT_BYTES|子 Agent 单条 SSE 行及事件的字节上限，默认256KiB；整条响应仍受角色总字节预算约束。
CHILD_MODEL_STREAM_EVENT_LIMIT|单次子 Agent 响应最多8192个数据事件，防止微小分块放大处理开销。
CHILD_PROGRESS_INTERVAL_MS|子 Agent 持久进度至少间隔2000毫秒，仅输出阶段和可见输出量，不存私有推理。
CHILD_PROGRESS_EVENT_LIMIT|每个子 Agent 模型步骤最多32条输出进度；达到上限后继续读取原响应，不继续写事件。
SCRIPT_WRITER_ENABLED|编剧默认开启；关闭只拒绝新生成和改稿，原任务读取、取消和恢复仍可用。
CONVERSATION_MODEL_OVERRIDES_ENABLED|默认允许用户在管理员清单内选择本会话模型；关闭后新任务采用全局默认，旧任务快照不变。
USER_PROMPT_PROFILES_ENABLED|默认允许个人提示词版本创建和选择，按账号隔离；关闭不删除已引用正文。
SCRIPT_CONFIRM_INHERIT_ENABLED|默认允许严格等价校验后的创作确认继承；不能绕过校验或替代图片、视频付费授权。
AGENT_ALLOWED_MODEL_LIMIT|每个角色的已登记模型清单上限，默认16；模型实际能力需独立验证。
AGENT_SETTINGS_ADMIN_LIMIT|全局模型设置管理员明确账号ID数量上限，默认64；空清单不给任何普通用户写权限。
AGENT_PROFILE_BYTES|每份不可变提示词正文UTF-8字节上限，默认64KiB；超过拒绝，不截断。
AGENT_PROFILE_VERSION_LIMIT|每账号保留的个人提示词版本总上限，默认256，包含归档；满额不删除被任务引用的旧正文。
AGENT_SETTINGS_PAGE_LIMIT|提示词版本列表每页上限，默认32；服务端按稳定游标读取。
AGENT_PROFILE_TRANSFER_SECONDS|个人或全局提示词每次正文传输的总墙钟期限，默认30秒；超时回收传输进程，SQL事务外执行。
CLUSTER_AGENT_PROFILE_TRANSFERS|全部API实例的提示词传输子进程预算，默认4；每实例向下均分，零份额不启动传输，不等待排队。
SCRIPT_WRITER_TASK_LIMIT|每对话编剧任务总上限，默认8，包含已完成任务。
SCRIPT_WRITER_SCENE_LIMIT|单份剧本场景数上限，默认128；超限拒绝，不截断作品。
SCRIPT_WRITER_CAST_LIMIT|单份剧本角色槽位上限，默认32；包括旁白角色。
SCRIPT_WRITER_LINE_LIMIT|单份剧本全片对白行总上限，默认512；局部改词不绕过总界。
SCRIPT_WRITER_FIELD_BYTES|剧本每个文本字段UTF-8字节上限，默认16KiB；标识另按固定协议限制。
SCRIPT_WRITER_REVISION_LIMIT|每编剧任务受理操作总上限，默认64，包含确定性改词和转拍摄。
SCRIPT_WRITER_REQUEST_LIMIT|每编剧任务累计模型步骤上限，默认8；失败不退回预留，不自动重发。
SCRIPT_WRITER_CLARIFICATION_LIMIT|编剧反问上限，默认2；仅主导演向用户提问，等待期间释放执行资源。
SCRIPT_WRITER_STEP_SECONDS|编剧单次模型请求总墙钟秒数，覆盖连接及完整响应。
SCRIPT_WRITER_STORAGE_SECONDS|每次编剧不可变对象传输总墙钟秒数，默认30；取消和超时回收子进程。
CLUSTER_SCRIPT_PAGE_TRANSFERS|长剧本单页读取的集群传输并发，默认4；所有API按部署数向下均分，零份额拒绝，繁忙不排队；与原API入口预算同时生效。
SCRIPT_PAGE_BYTES|新剧本预览每页编码字节上限，默认512KiB；降低后不影响原冻结页面读取。
SCRIPT_PAGE_ROWS|新剧本预览每页最多展示字段数，默认64；浏览器只缓存当前一页及有界编辑目录。
SCRIPT_PAGE_COUNT_LIMIT|新剧本预览最多页数，默认128；超限保留原稿并明确拒绝，不截断全文。
SCRIPT_PREVIEW_BYTES|新剧本预览包总字节上限，默认8MiB；按内容寻址一次归档，每次只读所选页范围。
SCRIPT_WRITER_EXECUTION_SECONDS|每编剧任务累计预留模型墙钟秒数，默认1440；等待用户不计入。
SCRIPT_WRITER_TOKEN_BUDGET|每编剧任务累计保守token预留，按输入字节加输出token上限计，不冒充实际费用。
SCRIPT_WRITER_OUTPUT_TOKENS|编剧模型单步输出token上限，默认16384；输出截断明确失败。
SCRIPT_WRITER_INPUT_BYTES|编剧完整模型请求JSON字节上限，默认1MiB；发送前检查。
SCRIPT_WRITER_RESPONSE_BYTES|编剧完整上游响应字节上限，默认1MiB，包含协议开销，推理正文不持久化。
SCRIPT_WRITER_SESSION_BYTES|编剧输入、原响应或结果对象单份字节上限，默认4MiB；SQL只存不可变引用。
LIBRARY_INDEX_OBSOLETE_SCAN_SECONDS|增量正常写入会立即按版本清旧行；另每隔默认60秒按素材主键有界扫描一批，回收迟到旧写带来的行。每批最多 CHANGE_BATCH_SIZE 项，不每两秒扫描全库。
LIBRARY_SEARCH_SCAN_LIMIT|检索为排除旧版本最多扫描的 Milvus 物理行数，默认8192；同时受总查询超时约束。达到上限仍不足目标页则明确稍后重试，不返回旧版本或假称空结果。
LIBRARY_INDEX_DESCRIPTOR_BYTES|索引器先批查长度，再按累计字节分批读取不可变 descriptor，逐版本解码；单批与单条默认16MiB，超限保留原版本和当前索引并明确失败，不截断。
DSH_NOTIFICATION_SPOOL_BYTES|每个 SDK 通知订阅的匿名磁盘环形队列容量，默认64MiB；超限显式中断该会话，不阻塞共享 RPC 读取线程，不重放未知付费请求。全局未匹配通知也受同一预算约束。
DSH_NOTIFICATION_EVENT_BYTES|单条序列化通知最大字节，默认8MiB；必须连同8字节帧头装入队列，超限显式失败。
EVENT_PAGE_BYTES|历史/SSE 每页原始 JSON 字节预算，默认4MiB；先查询长度再读取正文，同时保留条数上限和连续游标。单条超过页预算但未超过单条上限时单独返回。
EVENT_PAYLOAD_BYTES|历史/SSE 单条原始 JSON 最大读取字节，默认16MiB；超限返回明确错误，原始事件不删除、不截断。
EVENT_CONTEXT_BYTES|历史窗口补充上下文的累计原始 JSON 字节预算，默认16MiB；超限明确报错，不静默丢弃控制卡片。
ASR_TIMEOUT_SECONDS|离线语音转写单次子进程总墙钟，默认90秒，包含加载模型与识别；运行时不下载模型。超时回收本地进程组，不换模型或自动重试。
ASR_MAX_DURATION_SECONDS|本地语音转写最大音频时长，默认600秒；超限明确拒绝，不截取前段冒充完整转写。
ASR_MEMORY_BYTES|每个离线转写子进程地址空间硬上限，默认8GiB；原large-v3-turbo实测4GiB装载失败，8GiB通过。虚拟地址空间不等于RSS，集群上界仍按同时运行分析任务数乘此限制核算。
ASR_CPU_THREADS|每个离线转写子进程CPU线程数，默认1；模型num_workers固定1，不另建并发任务或绕过媒体准入。
ASR_OUTPUT_BYTES|转写输出JSON最大字节数，默认1MiB；超界明确失败，不无声截断台词。
ASR_SEGMENT_LIMIT|每次转写最多返回的时间片数量，默认2000；超界拒绝，防止异常媒体制造无界结果。
REFERENCE_ANALYSIS_MODEL_CALL_LIMIT|单个参考视频理解任务最多持久模型请求数，默认4；每段一次，原未知请求不得换模型或新身份重发。普通检索原3次预算不变。
REFERENCE_ANALYSIS_TIMEOUT_SECONDS|参考视频分析从原任务started_at起累计的总时限，默认900秒，包含素材准备、ASR和最多4段模型请求；接管不重新计时。普通素材检索仍沿原120秒期限。
STORYBOARD_TASK_LIMIT|每个对话的分镜任务总上限，包含已完成任务；由会话锁下的有界索引查询执行，不按实例放大。
STORYBOARD_REVISION_HISTORY_LIMIT|单方案最多归档完整分镜修订数，默认100；达到上限拒绝新修订，不删除历史Take或原付费身份。
STORYBOARD_REVISION_STATE_BYTES|新方案、修订归档和生成前累计正文预算，默认 8 MiB。已有方案和原任务回收按 32 MiB 硬上限处理。
STORYBOARD_REVISION_HISTORY_BYTES|单方案分镜历史状态累计最大字节，默认128MiB；旧原件保留，满额不自动清理。当前状态仅保留有界定位信息。
STORYBOARD_REQUEST_LIMIT|每个分镜任务累计模型步骤上限；反问、修改和失败均消耗预留，不自动退款或重发。
STORYBOARD_CLARIFICATION_LIMIT|子 Agent 最多反问轮数；问题交给主导演，等待用户时不保留模型请求或执行名额。
STORYBOARD_STEP_SECONDS|一次分镜模型请求的总墙钟上限，包含连接和响应读取；超时保留原请求，禁止自动重发。
STORYBOARD_STORAGE_SECONDS|分镜上下文和参考图每次对象传输总墙钟上限，默认 30 秒；独立宿主子进程执行，取消、超时和父进程退出时回收，不自动重发模型。
STORYBOARD_EXECUTION_SECONDS|单个分镜任务累计预留模型秒数上限；每步按 STEP_SECONDS 预留，等待用户不计入。
STORYBOARD_TOKEN_BUDGET|单个分镜任务累计保守 token 预算；每步按完整请求 UTF-8 字节数加最大输出 token 预留，不作为实际用量或费用展示。
STORYBOARD_OUTPUT_TOKENS|每次分镜请求的最大输出 token 数；截断响应明确失败，不自动追加模型调用补全。
STORYBOARD_INPUT_BYTES|完整分镜模型请求的最大 JSON 字节数，包含参考图；超过时在模型准入前拒绝，不静默截断。
STORYBOARD_RESPONSE_BYTES|一次分镜模型响应的最大字节数；有界读取，超过后记录原请求结果未确认。
STORYBOARD_SESSION_BYTES|分镜不可变上下文／结果对象的最大字节数；读取及写入均检查，SQL 只存引用。
ADMISSION_AUDIT_INTERVAL_SECONDS|每个类别完整核查成功后的间隔，默认一天；只报告，不阻断或修复业务。
ADMISSION_AUDIT_GAP_SECONDS|整个集群两次类别核查之间至少暂停的秒数，默认 5；等待时释放事务和连接。
ADMISSION_AUDIT_POLL_SECONDS|同配置 Indexer 独立对账线程调度轮询间隔，默认 30 秒；与素材巡检和 Milvus 无关。
ADMISSION_AUDIT_RETRY_SECONDS|类别失败或未完成核查后的初始退避秒数，默认 60；连续失败指数增长。
ADMISSION_AUDIT_RETRY_MAX_SECONDS|对账失败退避上限，默认 3600 秒；不得小于初始退避。
ADMISSION_AUDIT_QUERY_MS|每条只读对账 SELECT 执行时限，默认 2000 毫秒；超时报告未完成，不能当作账不平。
ADMISSION_AUDIT_LEASE_SECONDS|每次对账结果提交租约，默认 60 秒；必须覆盖两条查询与提交余量，同连接会话锁防止过期执行重叠。
CLUSTER_LIBRARY_EXPORT_SLOTS|素材导出独立集群执行名额，默认 2；每个媒体服务按部署数向下均分，本地线程与 SQL 集群检查同时生效，不占用剪辑或生成线程。
CLUSTER_LIBRARY_EXPORT_UPLOAD_SLOTS|BOSS 后台上传及清理的独立集群名额，默认 2；各媒体实例向下均分，SQL 全局限制，不占打包、剪辑或生成线程。
LIBRARY_EXPORT_UPLOAD_TIMEOUT_SECONDS|一次后台上传及全量远程校验的总墙钟，默认 3600 秒；父子双重截止，失败保留本地可下载包。
LIBRARY_EXPORT_UPLOAD_ATTEMPTS|上传或清理阶段自动尝试上限，默认 5 次；耗尽后保留原引用和本地副本，修复依赖后显式重试原任务，不重新打包。
LIBRARY_EXPORT_UPLOAD_RETRY_SECONDS|后台上传或清理初始退避秒数，默认 30；指数退避最高一小时，持久到期时间有索引，禁止热循环重试。
LIBRARY_EXPORT_QUEUE_LIMIT|集群排队、运行和未清理本地导出副本的总上限，默认 32；账号同时最多一个，达到上限返回 429，保留原请求标识和选择。
LIBRARY_EXPORT_MAX_BYTES|一次导出原始 ZIP 包合计字节上限，默认 20 GiB；执行前跨进程预留磁盘，逐块计数，超限明确失败，不提供不完整包。
LIBRARY_EXPORT_TIMEOUT_SECONDS|单次导出完整墙钟秒数，默认 3600；包含素材读取、打包和对象上传，父子进程双重截止，中断不自动重放。
LIBRARY_EXPORT_POLL_SECONDS|导出任务中心前台刷新间隔秒数，默认 1；只有当前页含活动任务时刷新，后台和离线暂停，失败退避。
LIBRARY_EXPORT_BATCH_SIZE|每批最多读取的素材与版本数量，默认 64，可配置 1–128；服务端游标逐批查询，禁止整库读取后再切片。
LIBRARY_EXPORT_BATCH_PAUSE_MS|两批查询之间强制停顿毫秒数，默认 500，可配置 100–5000；在事务和连接释放后等待，所有同类实例使用相同配置。
DSH_PRIORITY_PICK_PERCENT|本地轮次与 Harness 有名额后，先尝试优先对话的概率百分比，默认 75；选中类别无可领取任务则尝试另一类，不是运行名额比例，不增加高／普通两套运行计数。
PRIORITY_USER_CACHE_SECONDS|Redis 用户优先等级缓存 TTL，默认 120 秒；独立于任务标记，注册／等级更新提交后写入，后台定时刷新高等级。未命中／过期／故障按普通消息，不由消息触发回源。
PRIORITY_ACTIVE_CACHE_SECONDS|每个导演轮次／媒体任务独立活跃标记的 TTL，默认 120 秒；由有效续租和续办刷新，结束只移除自身。必须大于两倍心跳／媒体轮询／清理重试的最大间隔；消息读取不续期。
PRIORITY_REFRESH_SECONDS|用户等级缓存后台刷新尝试间隔，默认 15 秒；API 副本通过 Redis 周期键与短协调租约合并刷新，不由消息未命中触发。
PRIORITY_REFRESH_WALL_SECONDS|每次用户等级后台刷新最大墙钟秒数，默认 5；只按索引和游标分批读取，超时保留派生游标下轮继续，失去协调 token 不推进游标。
PRIORITY_REFRESH_BATCH_SIZE|每批按主键游标读取的高优用户数量，默认 500；SQL 连接释放后批量更新 Redis，禁止事务内网络 I/O。
CONVERSATION_COPY_MAX_ASSETS|复制对话时允许的附件总数上限，默认 10000；在同一事务内按 200 条分页读取、批量写入，超过上限保留原会话并拒绝本次复制。
CONVERSATION_WORKSPACE_MAX_FILES|单个对话权威 workspace 允许的文件条目上限，默认 10000；每次变更同步更新分页投影，超过时拒绝整次写入，禁止静默截断。
CONVERSATION_MATERIAL_REF_LIMIT|单个对话或任务可固定的精确素材版本上限，默认 2000；复制、继承和接力均先检查，防止异常引用把事务与内存放大。
CONVERSATION_DELETE_BATCH_SIZE|后台软删除一个对话时每个短事务处理的子记录数，默认 500；删除作业按主键游标续跑，不在 API 请求中锁住整段历史。
GENERATION_SCOPE_TARGET_LIMIT|单个计划内每个生成域及单张审批的最大对象数；所有目标必须明确展开，不能用空列表动态授权全部。
GENERATION_SCOPE_MAX_BYTES|单个计划的生成范围 SQL 摘要字节上限；超限拒绝整次修改，不截断目标。
GENERATION_INPUT_MAX_BYTES|新生成请求实际模型、提示词与参数的不可变输入字节上限，默认 64 KiB；超限在付费提交前拒绝。旧输入按 256 KiB 硬上限读取，不因调低创建限额丢失历史。
GENERATION_INPUT_STORAGE_SECONDS|生成原输入的单次对象传输绝对秒数，默认 30 秒；复用原隔离传输进程及媒体准入，超时回收进程，不能重发生成请求。
APPROVAL_ACTIVE_LIMIT|单个对话当前方案最多保留的待确认或已确认卡片数，默认 64；达到上限时要求先修改方案使旧确认失效，避免一次方案提交无界遍历历史确认。
VISION_STREAM_ENABLED|图片与视频识别是否请求流式返回，默认 1；根据实际推理／结果片段切换阶段。0 时仅显示识别处理中直到完整结果返回；不把等待响应称为系统排队，不采集或推断外部队列。
VISION_MAX_OUTPUT_TOKENS|单次图片识别的输出额度，默认 2048 token；部分模型把推理消耗也算入该额度。达到上限且结果未完成会明确失败，不自动重复调用，也不把残缺答案当成功。
VISION_MAX_RESPONSE_BYTES|单次 VLM 响应流累计字节上限，默认 2 MiB；包括协议元信息与推理片段，逐块计数，推理内容仅统计长度不保存。也约束非流式返回，避免异常上游无限占内存。
VISION_MAX_EVENT_BYTES|单条 VLM 流式事件／未结束行的字节上限，默认 64 KiB；防止单行无限增长。
VISION_PROGRESS_LOG_SECONDS|持续识别时的日志采样间隔秒数，默认 30；阶段切换立即记录，重复片段只周期打印统计；不为每个 token 查库或写进度。
VISION_REVIEW_BATCH_LIMIT|首次 read_file 可声明的图片清单最大数量，默认 16；每项需属于本对话且为图片，同内容别名不重复计数。总数已验证才显示第几／共几张，未知时仅显示本轮读取序号。每张仍独立调用，不合并成超长工具请求。
VIDEO_REVIEW_TIMEOUT_SECONDS|视频审片从原 job.started_at 起计算的总时限秒数，默认 120；包含 FFmpeg 技术检查、视频压缩和模型请求，模型只使用剩余额度。流式持续输出也受总时限控制；图片仍用 VISION_TIMEOUT_SECONDS。
VIDEO_REVIEW_MAX_OUTPUT_TOKENS|视频检查结构化报告的输出额度，默认 8192 token；可能包含模型推理用量，与单图默认 2048 分开配置。响应仍受 VISION_MAX_RESPONSE_BYTES 的内存预算限制。
CLI_MAX_OUTPUT_BYTES|可信任务 CLI 子进程 stdout 与 stderr 合计捕获上限，默认 16 MiB；日志边运行边转发，JSON 结果仍保留到完整解析。超限终止本次子进程并标明结果未完整读取，要求按原任务编号核对，避免盲目重复生成。
LIBRARY_TOTAL_CACHE_MAX_BYTES|本机所有进程素材缓存总预算，默认 200 GiB；下载前通过共享锁和持久预留文件原子核算并发峰值，包含旧进程目录和 staging。活跃预留保守计费，进程退出后自动识别回收；不删除在用版本。
LIBRARY_CACHE_GC_BATCH_SIZE|每轮本地 SQLite 缓存清理最多检查的 LRU 候选数，默认 100；未清到低水位时留待后续轮次，避免一次扫描全部缓存记录。
LIBRARY_USAGE_REPAIR_BATCH_SIZE|每个 Indexer 周期读取的素材引用计数候选，默认 100，实际每批至多 128；只检查非负及零值／引用存在性，不在线覆盖计数，精确重算与修复须停写。
BROWSER_BOOTSTRAP_RETRY_MS|页面首次初始化遇 429／503 或网络错误时的退避基准毫秒数，默认 30000；已有成功读取的公共配置会缓存，重试不重复获取。保留首页输入，后台或离线暂停，不重复注册界面事件。首次配置本身不可读时使用代码默认值。
BROWSER_BOOTSTRAP_RETRY_MAX_MS|首次进入连续失败时的最大退避基准毫秒数，默认 120000，随后加 0–100% 随机抖动；实际等待不短于服务端 Retry-After。
LIST_PAGE_SIZE|所有可浏览列表的默认单页条数，默认 24；显式提供 page_size 时可覆盖，但不超过 LIST_MAX_PAGE_SIZE。素材馆、会话、方案、目录、预设、文件及各类记录均有分页；文件页面对附件与工作区各应用一次此上限。消息事件仍用 EVENT_BATCH_SIZE。
LIST_MAX_PAGE_SIZE|浏览列表允许请求的最大单页条数，默认 100；超限 422，不允许一次取全量。新前端读取 /api/limits 的分页配置；单条详情内的素材文件和更新记录也独立分页。
BROWSER_HISTORY_MAX_ITEMS|每个已加载会话保留的最近消息条目／事件游标窗口，默认 400；更早内容按需向服务器请求一页，单独显示，不倒退实时事件游标。辅助回执映射也按此规模回收，避免长时间打开持续积累。
BROWSER_HISTORY_CATCHUP_PAGES|一次恢复前台最多连续补取的事件页数，默认 3；超过仍有积压则改为最近窗口并保留向前翻页入口，避免把整个长历史自动加载。
BROWSER_RUN_CACHE_LIMIT|单会话浏览器方案详情缓存数，默认 4；旧缓存按请求／插入顺序释放，可重新读取。
BROWSER_TAB_CACHE_LIMIT|浏览器同时保留完整消息及方案数据的会话数，默认 3（含当前会话）；其他会话仍保留元信息，重新打开后按最近窗口恢复。正在提交／等待提交的草稿暂不回收，另受等待消息上限约束。
BROWSER_WAITING_MESSAGE_LIMIT|当前浏览器页面同时自动提交或等待空位的消息数，默认 3；超过保留草稿并提示稍后手动重试，不再创建新的自动重试循环。不同浏览器窗口分别计算，服务器账号额度仍跨实例统一。
SSE_RESERVATION_GRACE_SECONDS|SSE 在 MySQL 中固定预留名额的额外宽限秒数，默认 5。预留有效期为 EVENT_RECONNECT_SECONDS + EVENT_HEARTBEAT_SECONDS + 此值，默认 75 秒；完整响应在前两项合计（默认 70 秒）内结束，不能在预留到期后继续发送。不做周期 SQL 续期，正常断开立即 DELETE；崩溃遗留名额按数据库时间失效。
SSE_QUOTA_SHARDS|SSE 集群总额投影的固定分片数，默认 8；从随机起点依次选择仍有额度的固定分片，仅降低全局计数锁竞争，不是服务实例编号；每片额度仍为集群总量向下均分，余数不分配。
SSE_REAP_BATCH_SIZE|每次建连或维护事务最多回收的过期 SSE 预留数，默认 200；未处理的过期记录留待后续有界回收，正常断开仍立即释放。
REDIS_CLUSTER_MODE|Redis 客户端路由方式：0（默认）连接独立 Redis 或提供单入口的托管代理；1 使用 RedisCluster 处理原生集群 MOVED 路由，需 TCP／TLS 地址和可达的节点地址，不能使用 Unix socket。应用脚本相关键使用同一 hash slot，不做跨 slot MULTI；Pub/Sub 仍为普通全局通知。修改后重启服务，不修改托管 Redis 的部署、内存或淘汰策略。
LIBRARY_ITEM_JSON_BYTES|每个素材包中所有 JSON 文件的合计字节上限，默认 8 MiB；在批量解析前检查，防止很多小 JSON 累加。共享系统资源会作为一份元信息加载，其合计另受 LIBRARY_METADATA_BYTES 限制。
CLUSTER_RESOURCE_CONNECTION_LIMIT|集群同时进行的资源响应上限，默认 16，按 API 进程数向下均分；文件、下载、运行方案读取从请求开始直到响应体完成／断线才释放，避免慢下载在返回响应头后继续无限积累。满时 503 加 Retry-After；不能占用取消专用额度。份额为 0 会关闭此类读取。
INGRESS_LOG_ROTATE_SECONDS|API 日志监督进程检查项目 Nginx 错误日志大小的间隔秒数，默认 5。超过 LOG_MAX_BYTES 时保留末尾一个文件长度并轮转 LOG_BACKUP_COUNT 份，再截断原文件；两次检查之间可能短暂超限，截断窗口可能丢少量并发日志；API 停机期间不轮转。
CLUSTER_HTTP_CONNECTION_LIMIT|集群 API HTTP 传输层并发上限，按 API 进程数向下均分，包含 SSE 和保持连接；默认 256。Uvicorn 超限直接返回 503（可能为纯文本、无 Retry-After），浏览器按默认 30 秒退避。必须覆盖 API 并发预算加 SSE 份额；传输层饱和时无法保证取消请求立即到达 API。
API_KEEPALIVE_SECONDS|API 空闲 HTTP 保持连接秒数，默认 2；缩短空闲连接占用，不改变正在运行的 SSE 时限。
API_LISTEN_BACKLOG|每 API 监听 socket 的内核待接入连接队列长度，默认 128；实际还受主机内核上限约束，队列外连接可能超时。
API_REJECTION_LOG_SECONDS|鉴权前拒绝请求的日志聚合间隔秒数，默认 5；按 HTTP 状态统计，同时聚合 Uvicorn 的传输层并发拒绝警告，避免洪峰中每次拒绝都生成日志。已准入请求的异常仍单独记录；最后一个窗口在后续请求到来时输出。
CLUSTER_READ_RPS|普通 GET／HEAD 查询集群每秒速率，默认 100；含首页会话列表、轻量状态、历史、素材检索和 healthz，鉴权前内存判定。按 API 进程数向下取整。
CLUSTER_RESOURCE_RPS|文件、结果、运行方案和下载读取的集群每秒速率，默认 60；与普通查询分开，保留已受理任务交付通道。
CLUSTER_CONTROL_RPS|取消与单任务状态查询的集群每秒速率，默认 20；与图片和下载分开，不因预览加载占满令牌。
CLUSTER_WRITE_RPS|未归入登录、注册、提交的其他写请求集群每秒速率，默认 20；包含空建、复制对话、文件上传意向、完成确认、素材修改和删除。复制对话还需提交额度。
CLUSTER_READ_RATE_BURST|普通查询、资源读取、取消／状态三类各自允许的额外立即突发量，默认集群 32；向下均分后每进程再加 1 个基础令牌，空闲最多累积到此值。提交单独使用 CLUSTER_SUBMIT_RATE_BURST；其他写类使用 CLUSTER_WRITE_RATE_BURST。
CLUSTER_API_CONTROL_RESERVED|在 CLUSTER_API_RESERVED_REQUESTS 内再预留给取消及单任务查询的集群并发数，默认 4；图片、下载和 SSE 握手也不能占用。不能超过预留总量。
API_JSON_MAX_BYTES|非流式写请求在解析与鉴权前允许读取的最大字节数，默认 1 MiB；即使没有或伪造 Content-Length 也逐块检查，超限 413；原始 ZIP／附件走独立流式大小限制。
API_BODY_READ_SECONDS|非流式写请求正文的总接收时限秒数，默认 15；慢速正文返回 408 并释放 API 槽位，不访问数据库。
API_UPLOAD_SECONDS|原始 ZIP 或附件上传的正文接收时限秒数，默认 600；只限制接收，不中断已开始的校验、BOSS 写入或入库事务；超时 408。
CLUSTER_LIBRARY_UPLOAD_CONCURRENCY|集群同时处理素材库 ZIP 导入的 API 请求数，默认 2；按 API 进程数向下均分，覆盖接收、校验、完整目录验证到入库。份额为 0 的部署会拒绝导入，应配置总量不小于 API 进程数。超限 503 并带 Retry-After，尚未创建上传记录。
LIBRARY_CACHE_MAX_BYTES|单个服务进程独立按需素材包缓存的峰值字节预算，默认 20 GiB；只缓存任务真正引用的精确 item version，不包含整库副本。超限时仅清理无活动任务引用且没有本地读锁的 LRU 包。
LIBRARY_MAX_ITEMS|历史素材 snapshot 的返回项数、导出提交及执行项数上限，默认 100000。每个执行槽按三份工作副本预留，每份按每项 2048 字节追加预算。单独遵守归档字节限制。不是入库或 Indexer 素材数硬限，不限制历史版本总数；API 与媒体服务必须使用相同值。
LIBRARY_REFERENCE_LIMIT|一个素材元信息最多引用的角色或小队数量，默认 1000；发布前使用单表批量查询校验，防止异常包构造超大 IN 查询。
LIBRARY_SEARCH_DOCS_PER_ITEM|单个素材包最多生成的 Milvus 文档数，默认 5000；共享包中的预设和风格分别计一条，超过时要求拆包。
LIBRARY_SEARCH_CANDIDATES|每次 Milvus 中文 BM25 最多召回并交给 Fit Check 的候选数，默认 300；Fit Check 只做负边界和意图冲突判定，不执行本地全文检索。
CLUSTER_LIBRARY_SEARCH_RPS|API 和导演 Worker 合计的素材检索持续速率，默认 1000 次／秒；按 API_INSTANCE_COUNT + DSH_WORKER_COUNT 向下均分，所有同类型实例配置相同。实际值须按 Milvus 与 API 数据补全链路压测校准。
CLUSTER_LIBRARY_SEARCH_BURST|素材检索集群可吸收的短突发令牌总量，默认 250；按 API 与 DSH 检索进程数向下均分，余数保留。令牌按持续 QPS 补充，使一轮导演的模板／角色／预设多次检索不被误判为洪峰。
CLUSTER_LIBRARY_SEARCH_CONCURRENCY|API 和导演 Worker 合计同时执行的 Milvus 查询加 Fit Check 数量，默认 64；按检索进程总数向下均分，用于保护搜索服务和 Python 重排 CPU。
LIBRARY_SEARCH_STATE_CACHE_SECONDS|每个检索进程缓存 MySQL 已发布 Milvus collection 指针的秒数，默认 2 秒；collection 发布后不可变，短缓存只减少每次检索前的重复 SQL，不改变 MySQL 权威或素材 X/Y 绑定。
LIBRARY_STARTUP_SECONDS|业务进程首次等待 Milvus alias 追平 MySQL revision、初始化本机 cache-state SQLite 的最大秒数，默认 600；超时退出，不能领取依赖素材的任务。
LIBRARY_SEARCH_TIMEOUT_SECONDS|单次 Milvus 健康检查或用户检索超时秒数，默认 5；超时明确返回检索暂不可用，不回退到 MySQL 模糊扫描。
LIBRARY_INDEX_POLL_SECONDS|两个相同配置的 material-indexer 检查增量和竞争领导租约的间隔，默认 2 秒；热备只做轻量状态读取。
LIBRARY_INDEX_ERROR_RETRY_SECONDS|Indexer 一轮失败后的重试间隔，默认 10 秒；失败不推进 change id，也不切换 alias。
LIBRARY_INDEX_LEASE_SECONDS|Indexer 的 MySQL 领导租约时长，默认 900 秒；必须大于一次 Milvus 操作超时。进程使用随机临时 token，不配置实例编号。
LIBRARY_INDEX_OPERATION_SECONDS|创建、加载、flush 或大批量写 Milvus 的单次超时，默认 300 秒；超时后旧 alias 继续服务。
LIBRARY_INDEX_BUILD_PAGE_SIZE|全量基准从 MySQL 稳定主键游标读取的单页行数，默认 500；数据库连接仅在分页读取期间持有，远端写入不占连接。
LIBRARY_INDEX_CHANGE_BATCH_SIZE|一次读取 change log 或替换素材 item id 的上限，默认 500；失败批次按相同主键幂等重试。
LIBRARY_INDEX_WRITE_BATCH_SIZE|一次 Milvus insert/upsert 的文档数，默认 500；同时限制单请求序列化内存。
LIBRARY_INDEX_AUDIT_BATCH_SIZE|一致性核对从 Milvus 迭代读取 doc_hash 的单页文档数，默认 1000；不扫描 MySQL 素材正文。
LIBRARY_INDEX_RECONCILE_SECONDS|Milvus 文档数与异或摘要核对周期，默认 1800 秒；不一致立即请求全量基准重建。
LIBRARY_USAGE_RECONCILE_SECONDS|素材引用有界不变量巡检周期，默认 86400 秒；主键分批、只读检查并报告异常，不代表完整计数已校验。精确审计与修复进入停写维护。
LIBRARY_INDEX_FULL_REBUILD_SECONDS|即使增量和核对正常，距离上次全量基准的最长秒数，默认 604800（7 天）；低峰构建新 collection 后原子切 alias。
LIBRARY_INDEX_OLD_COLLECTION_GRACE_SECONDS|旧 Milvus collection 退出 alias 后的最短回滚保留时间，默认 86400 秒；到期前绝不清理。
LIBRARY_INDEX_OLD_COLLECTION_LIMIT|回滚宽限结束后仍保留的最近旧基准数，默认 2；清理只删除 Milvus 派生索引，不删除 MySQL/BOSS。
LIBRARY_INDEX_VERIFY_SAMPLES|alias 切换前按主键读取核对的样本数，默认 20；完整数量与摘要另行校验。
LIBRARY_INDEX_PROCESS_STALE_SECONDS|Indexer 心跳超过此秒数在素材馆显示离线，默认 30；不参与租约判定，领导权只认数据库时间。
MATERIAL_INDEXER_COUNT|集群 material-indexer 部署进程数，默认且最少 2；所有实例配置完全相同，一个持租约写索引，其余热备，不按编号分额度。
LIBRARY_PACKAGE_CACHE_TTL_SECONDS|任务释放后完整素材包在本进程保留的热缓存秒数，默认 7 天；没有 active 引用和文件锁后才可按 LRU 清理，MySQL 版本与 BOSS 原件不受影响。
LIBRARY_CACHE_CLEANUP_SECONDS|每进程检查按需素材包缓存清理的间隔秒数，默认 60；上一轮未结束时跳过，不堆积清理线程。
LIBRARY_CACHE_HIGH_WATERMARK_PERCENT|本进程缓存达到容量预算的百分比后触发压力清理，默认 85；只清理非 active 包。
LIBRARY_CACHE_LOW_WATERMARK_PERCENT|压力清理停止的容量百分比，默认 70，必须低于高水位，形成回差避免反复抖动。
LIBRARY_PATH_MAX_BYTES|ZIP 内单条 UTF-8 相对路径的最大字节数，默认 512；过长立即提示缩短路径，避免空文件和极长文件名放大索引内存。
LIBRARY_ZIP_DIRECTORY_BYTES|ZIP 文件表字节上限，默认 8 MiB；在 zipfile 建立条目对象前检查尾部目录声明，并再校验真实条目数；不支持多卷或 ZIP64，提示拆包上传。
STORAGE_REQUIRE_DATA_DISK|默认 1，启动时要求 XIAOBAI_DATA 与根文件系统设备不同，并拒绝 NFS、CIFS、CephFS、GlusterFS、Lustre 等共享文件系统；应用运行数据、配置、临时文件和缓存均留在节点本地数据盘。0 仅供自知后果的隔离开发；不会清理任何系统分区文件。
STORAGE_MIN_FREE_BYTES|每次受控上传／素材镜像构建预计峰值之外保留的空闲字节数，默认 1 GiB；不够时明确返回容量不足或上报同步错误。它是预检查，不是跨项目文件系统配额，其他程序仍可能同时耗尽磁盘。
LOG_MAX_BYTES|每个 systemd 服务单元 stdout／stderr 单个日志文件的轮转字节数，默认 4 MiB；服务输出写 XIAOBAI_DATA/logs，超长行按 64 KiB 分段，单次写入可能超过目标最多一段。Nginx 独立轮转也读取此设置，检查间隔见 INGRESS_LOG_ROTATE_SECONDS。
LOG_BACKUP_COUNT|每个服务角色共享 stdout／stderr 日志和项目 Nginx 错误日志的轮转副本数，默认 3；相同角色进程用文件锁协调，不读取 systemd 实例编号。
CLUSTER_API_DB_CONNECTION_LIMIT|API 进程持有的 MySQL 连接集群预算，默认 16，向下均分；申请失败立即返回 database_busy／503，不在进程内继续排连接队列。覆盖 SSE、同步线程和普通 API 事务；不包含 Worker、CLI 子进程及运维脚本，不能当作全系统 151 连接的证明。
CLUSTER_API_DB_CONTROL_RESERVED|API MySQL 总预算中只给取消及单任务状态查询的份额，默认 2；同样向下均分，普通查询和图片不能占用，必须保留至少 1 个普通 SQL 连接。
LIBRARY_DEFAULT_ADMIN|素材库默认记录管理权限：1（默认）允许已登录用户查询全部上传记录；0 时只有名单用户可查询全部记录。无论此值及管理员名单如何，修改／删除均严格限定原上传者，不能越权；删除始终为软删除。
LIBRARY_UPLOAD_STALE_SECONDS|未结束的上传记录超过此秒数没有更新时，展示为上传中断并提示重新上传；默认 900 秒，用于识别连接或进程中断的记录，不是处理事务的强制超时。
LIBRARY_UPLOAD_SCAN_ROWS|上传记录复杂筛选单次检查的候选数量，默认 256，至少覆盖请求页大小；未查完返回继续游标，不因无命中扫描完整历史。最多多读 1 条判断后续范围。
LIBRARY_SNAPSHOT_BATCH_SIZE|普通素材历史快照单事务探测的素材数量，默认 64，最大 128；每条历史查询按 item_id 和 revision 范围沿索引取 1 条。
LIBRARY_SNAPSHOT_BATCH_PAUSE_MS|普通素材历史快照批次之间的间歇毫秒数，默认 100，最少 50；等待时已释放事务和连接，使用固定 revision 和素材上界，不持全库长事务。
LIBRARY_SYNC_ENABLED|集中素材库开关：0 使用原本机模板目录；初始导入并验证后设 1，API、导演和媒体服务从线上版本同步本机镜像。
LIBRARY_SYNC_SECONDS|每个服务进程独立缓存的同步检查间隔秒数；本进程上一轮未结束则跳过顺延，不与其他进程共享缓存；各实例配置相同。
LIBRARY_SYNC_ACTIVE_SCAN_LIMIT|素材状态每次最多读取的最近心跳记录数；按时间索引读取，超限明确返回状态暂不可用，不把截断值当作真实在线数量。默认 1024，范围 16–8192。
LIBRARY_MAX_PACKAGE_BYTES|上传 ZIP 包的最大字节数，默认 512 MiB；流式接收时检查，不将整个包载入内存。
LIBRARY_MAX_EXPANDED_BYTES|单素材包解压后总字节上限，默认 2 GiB；解压前按 ZIP 文件表累计，并检查实际输出大小。
LIBRARY_MAX_FILES|每个 ZIP 素材包允许的文件表条目总数，包含目录；默认 10000。
LIBRARY_METADATA_BYTES|单素材 manifest／JSON 数据文件的最大字节数，默认 2 MiB；不限制自动生成的全库索引。
LIBRARY_PREVIEW_BYTES|自动提取的预览图片最大字节数，默认 8 MiB；超过时仍可上传素材包，但不生成该预览。
API_INSTANCE_COUNT|集群 API Worker 进程总数；请求、SQL、SSE 和搜索额度均按此值向下均分。不是 systemd 单元数。
API_DEPLOYMENT_COUNT|集群 API 服务部署单元数；每个单元内部启动 floor(API_INSTANCE_COUNT / API_DEPLOYMENT_COUNT) 个完全相同的 Uvicorn Worker，余数不分配。当前单机双 API 使用总进程 2、部署数 1；两台机器各一进程时使用总进程 2、部署数 2。
CLUSTER_SSE_CONNECTION_LIMIT|集群 SSE 长连接总上限，由 MySQL 固定期限预留统一计数；API 先按进程数均分本地上限，不依赖 Redis 键的存活或 Nginx。建立／关闭各一次事务，不高频续期。
SSE_OWNER_CONNECTION_LIMIT|同账号跨 API 实例允许的 SSE 连接数；超出返回 429，不影响任务继续执行。
SSE_CONVERSATION_CONNECTION_LIMIT|同对话跨实例允许的 SSE 连接数，限制多标签页重复订阅；超出返回 429。
SSE_RETRY_SECONDS|SSE 配额不足或不可用时的 Retry-After 秒数；与普通提交的 QUEUE_RETRY_SECONDS 分开。
CLUSTER_SSE_CONNECT_RPS|集群 SSE 新建连接的每秒速率预算；API 按 API_INSTANCE_COUNT 向下均分，在登录查库前检查。
SSE_CONNECT_IP_RPS|兼容旧配置保留；Nginx 限流已回退，此参数不再生效；API 不信任未经验证的客户端 IP 请求头。
BROWSER_SSE_RETRY_MS|SSE 异常或拒绝后的首次退避基准毫秒数；连续失败翻倍，最后再加 0–100% 抖动。
BROWSER_SSE_RETRY_MAX_MS|SSE 异常退避基准的最大毫秒数；抖动后实际间隔最多为此值的两倍；连接成功后重置失败计数。
BROWSER_SSE_RECONNECT_MS|正常连接到期轮换时的短重连基准毫秒数；与异常退避区分，避免正常轮换丢失长时间进度。
INGRESS_INSTANCE_COUNT|兼容旧入口配置保留；不参与 API 限速、并发或 SSE 连接份额计算。
DSH_WORKER_COUNT|集群 Python 导演 Worker 总数；用于均分对话并发和原生 Harness 总数；0 表示部署侧停用该角色。
MEDIA_WORKER_COUNT|统一媒体 Worker 集群部署数；图片、视频、编辑、检索的独立线程预算均按此数向下均分；0 表示部署侧停用服务。
CLUSTER_IMAGE_GENERATION_ADMISSION_SLOTS|图片生成新执行线程的集群预算，独立于视频、编辑和检索；零份额待机。
CLUSTER_IMAGE_GENERATION_POLL_SLOTS|图片生成续办线程的集群预算，独立于新执行线程。
CLUSTER_GENERATION_ADMISSION_SLOTS|视频生成新执行线程的集群预算；按 MEDIA_WORKER_COUNT 向下均分。
CLUSTER_GENERATION_POLL_SLOTS|视频生成续办线程的集群预算；按 MEDIA_WORKER_COUNT 向下均分。
CLUSTER_EDITING_ADMISSION_SLOTS|编辑新执行线程的集群预算；按 MEDIA_WORKER_COUNT 向下均分。
CLUSTER_EDITING_POLL_SLOTS|编辑续办线程的集群预算；按 MEDIA_WORKER_COUNT 向下均分。
CLUSTER_IMAGE_GENERATION_CONCURRENCY|MySQL 原子限制的图片生成任务全局运行数；等待仍占用，0 暂停新执行。
CLUSTER_GENERATION_CONCURRENCY|MySQL 原子限制的视频生成任务全局运行数；等待仍占用，0 暂停新执行。
QUEUE_IMAGE_GENERATION_LIMIT|集群已受理图片生成任务总上限，包含排队与运行。
QUEUE_IMAGE_GENERATION_MAX_WAIT_SECONDS|图片生成排队期限秒数；到期明确失败并释放准入。
CLUSTER_DISCOVERY_ADMISSION_SLOTS|集群素材发现新任务执行线程总预算；按统一媒体 Worker 数向下均分，零份额待机。
CLUSTER_DISCOVERY_POLL_SLOTS|集群素材发现续办线程总预算；与生成、剪辑线程池分离，按统一媒体 Worker 数向下均分。
CLUSTER_DISCOVERY_CONCURRENCY|MySQL 原子限制的发现任务全局运行数；等待外部结果仍占用，接管不重复占位，0 暂停新任务执行。
QUEUE_DISCOVERY_LIMIT|集群已受理素材发现任务总上限，包含排队和运行，与剪辑队列分离。
DISCOVERY_MODEL_INFLIGHT_LIMIT|集群素材发现模型未决请求总数，started/unknown 及归档请求继续计入；完成回执释放在途，不因任务失败或租约接管清零。
DISCOVERY_MODEL_REQUESTS_PER_MINUTE|集群最近一分钟素材发现模型提交上限，由 MySQL 互斥记录和实际请求账本约束；归档不返还速率额度。
BILI_SEARCH_TIMEOUT_SECONDS|B 站单次搜索 HTTP 期限，扣除服务发现已用秒数，受素材发现任务总期限限制。
BILI_SEARCH_DETAIL_ENABLED|是否允许搜索候选补查 B 站视频详情。0 仅使用已有元数据，1 允许可选补查。直接链接和分析必需读取不受影响。
DISCOVERY_TIMEOUT_SECONDS|单个素材发现任务自首次执行起的总墙钟秒数，包含容量等待；超时终止原 CLI 进程组，模型未决调用按原任务对账，不自动重放。
QUEUE_DISCOVERY_MAX_WAIT_SECONDS|素材发现任务排队期限秒数；到期明确失败并释放准入计数。
LIVE_CACHE_SECONDS|会话活动状态的 Redis 缓存最长有效秒数；事件提交后立即失效，不等待 TTL。
LIVE_AUTH_CACHE_SECONDS|轻量状态接口的登录缓存秒数；不超过真实会话有效期；退出登录撤销，数据库外部直接删除存在该时长的延迟。
LIVE_CACHE_LOCK_SECONDS|冷状态快照的 Redis 分布式锁秒数；并发请求遇锁退避，不同时回查 MySQL。
BROWSER_STATE_REFRESH_RETRY_MS|状态快照竞争的首次再查询毫秒数；指数退避并加抖动，不适用于依赖故障或容量拒绝。
BROWSER_STATE_REFRESH_RETRIES|每次连续快照竞争允许的短退避次数；仅成功快照清零，超过次数沿用普通排队退避，0 禁用短退避。
BROWSER_QUEUE_POLL_MS|已受理、排队中会话的状态检查基准毫秒数；实际间隔为基准的 1–2 倍，主要读 Redis。
BROWSER_IDLE_POLL_MS|空闲会话的状态检查基准毫秒数；实际间隔为基准的 1–2 倍；不建立 SSE。
CLUSTER_API_REQUEST_LIMIT|集群 API 请求并发预算；0 为自动：ceil(CLUSTER_SUBMIT_RPS × API_TARGET_SECONDS) + CLUSTER_API_RESERVED_REQUESTS；正整数直接覆盖总量。每 API 进程向下均分，不包含响应头返回后的流传输时长。
CLUSTER_API_RESERVED_REQUESTS|API 总预算中预留给查任务、取消、事件和下载的份额；普通请求额度为总额度减预留额度，其中控制专用额度见 CLUSTER_API_CONTROL_RESERVED。
API_TARGET_SECONDS|自动推导 API 并发额度时采用的可容忍请求处理时长，单位秒，默认 2 秒。仅用于容量计算，不强制取消数据库事务；显式配置并发总量后不参与计算。
CLUSTER_SUBMIT_RATE_BURST|提交类额外立即放行的集群突发量，默认 8；按 API 进程数向下均分后每进程加 1 个基础令牌。两 API 时各可短时放行 5 次，空建会话仅计入普通写入，复制会话与第一条消息共享提交速率。0 仅保留基础令牌。其他入口不受此项影响，余数不分配。
CLUSTER_WRITE_RATE_BURST|普通写类额外立即放行的集群突发量，默认 32；按 API 进程数向下均分后加 1 个基础令牌。双 API 时各 17，覆盖最多 8 个附件的申请/完成连续请求；持续速率仍由 CLUSTER_WRITE_RPS 控制，普通并发与控制预留不变。0 只保留基础令牌。
CLUSTER_API_RATE_BURST|登录、注册和 SSE 握手额外立即放行的集群突发量（查询/资源/控制、提交与普通写入另有配置）；按 API 进程数向下均分后，再加每进程 1 个基础令牌。默认 0，速率 10 时单进程约每 100ms 放行一次，空闲不积攒额外突发。区别于 Nginx 的 CLUSTER_INGRESS_BURST。
MAX_INPUT_FILES|每条消息或剪辑请求最多附带的文件数。
MAX_UPLOAD_BYTES|单个上传文件或生成产物下载的最大字节数。上传另受入口 client_max_body_size 限制。
MAX_MESSAGE_CHARS|单条用户消息允许的最大字符数。
LOGIN_SESSION_SECONDS|登录 Cookie 和数据库会话的有效秒数。
EVENT_BATCH_SIZE|一次 MySQL 事件查询最多读取的记录数；历史接口分页和 SSE 补历史共用。
EVENT_POLL_SECONDS|运行中 SSE 的兜底查询间隔秒数；Redis 通知会提前唤醒，不等待该间隔。
EVENT_HEARTBEAT_SECONDS|SSE 保活消息间隔秒数；心跳本身不查询数据库。
EVENT_RECONNECT_SECONDS|单条 SSE 最大连接时长秒数；到期重连并重新校验登录。
BROWSER_REQUEST_TIMEOUT_MS|浏览器发送消息等请求的超时毫秒数；超时不等于任务未受理，重试仍用原 request_id。
BROWSER_ACTION_TIMEOUT_MS|浏览器等待工作台操作结果的最长毫秒数；到期提示排队，不取消后台任务。
BROWSER_ACTION_POLL_MS|工作台操作结果检查间隔毫秒数；区别于普通会话的 Redis 状态轮询。
BROWSER_ACTIVITY_POLL_MS|首页会话列表刷新基准毫秒数；实际间隔为基准的 1–2 倍；后台标签页跳过；此接口仍查询 MySQL。
CLUSTER_DSH_HARNESS_COUNT|集群原生 DS Harness 总数；每导演 Worker 按总数除以部署数向下取整，余数不分配；不能少于启用的 Worker 数。
DSH_SUPERVISOR_SECONDS|每个原生 Harness 进程的退出检测间隔秒数；也清理 SDK 未被会话订阅消费的生命周期通知。
DSH_RESTART_MAX_SECONDS|原生进程连续启动失败时的最大退避秒数；不是对话执行超时。
DSH_SESSION_CLOSE_SECONDS|单会话取消、释放及相关控制 RPC 的等待秒数；超时不会转为关闭整个共享进程。
DSH_TOOL_TIMEOUT_SECONDS|导演工具执行及桥接等待秒数；须覆盖文档预处理和 VISION_TIMEOUT_SECONDS，并留出回传余量，避免识别请求被外层提前截断。
DSH_TOOL_CORRECTION_RETRIES|同一导演轮次内，同一工具因无副作用的输入参数校验失败后允许改参重试的次数，默认 5；相同参数立即拒绝，权限、素材绑定、授权和未知副作用错误不适用。
DSH_TOOL_TRANSIENT_RETRIES|同一导演轮次内，同一工具遇到已知无副作用临时错误时允许原参数重试的次数，默认 5；queue_busy、用户授权错误和未知副作用不适用。
DSH_SCRIPT_PATCH_BATCH_SIZE|导演一次原子剧本补丁允许包含的最大镜头数，默认 6；多镜剧本按此大小分批，每批一次提交，最后一批可少于上限。
CLUSTER_DIRECTOR_CONCURRENCY|集群同时运行的导演轮次硬上限，由 MySQL 检查；本地线程数为总量除以导演部署数向下取整。
DIRECTOR_OWNER_CONCURRENCY|同账号跨不同对话的导演轮次并发上限，默认 2，由 MySQL 账号锁复核；同一对话仍串行，且仍受集群导演总并发限制。1 可恢复旧的跨对话串行行为。
QUEUE_DIALOGUE_LIMIT|集群已受理的用户提交类导演轮次总上限，包含排队和运行；内部结果续接轮次保留通道。
QUEUE_GENERATION_LIMIT|集群已受理的生成任务总上限，包含排队和运行。
QUEUE_EDITING_LIMIT|集群已受理的剪辑与视频分析媒体任务总上限，包含排队和运行。
QUEUE_OWNER_LIMIT|同账号、同队列类别的已受理额度，包含排队和运行；对话、视频生成、图片生成、剪辑、素材发现分别计数。
QUEUE_RETRY_SECONDS|过载响应 Retry-After 秒数；浏览器等待此值的 1–2 倍；后台生成遇本地容量限制也按此延后。
QUEUE_MAX_WAIT_SECONDS|导演队列最大等待秒数；取任务时超时标失败；最老排队项达到该值时暂停该类新准入。
QUEUE_GENERATION_MAX_WAIT_SECONDS|生成队列最大等待秒数；不限制已经运行的远端生成时长。
QUEUE_EDITING_MAX_WAIT_SECONDS|剪辑队列最大等待秒数；不限制已运行任务的执行时长。
CLUSTER_DIRECT_NETWORK_SLOTS|供应商异步提交、查询和产物下载的并发预算。每个发送步骤在建立意图前预留名额，另受原供应商在途上限约束。 按媒体实例数向下均分。
CLUSTER_DIRECT_DNS_SLOTS|供应商及下载域名解析线程上限。不得低于分配的网络并发，阻塞的系统解析结束才回收。 按媒体实例数向下均分。
CLUSTER_DIRECT_SQL_SLOTS|直连任务的短事务线程数。网络请求和验收期间不占用事务。 按媒体实例数向下均分。
CLUSTER_DIRECT_FILE_SLOTS|直连文件分块读写、哈希和编解码线程数。 按媒体实例数向下均分。
CLUSTER_DIRECT_STORAGE_SLOTS|直连私有回执及结果对象上传、回读和恢复的并发预算。 按媒体实例数向下均分。
CLUSTER_DIRECT_VERIFY_SLOTS|直连媒体校验子进程并发数，进程回收后释放。 按媒体实例数向下均分。
CLUSTER_DIRECT_RENEW_SLOTS|直连任务独立续租线程数，不与交付和普通事务共用。 按媒体实例数向下均分。
PROVIDER_INFLIGHT_LIMIT|集群上游在途请求上限；已受理、正在提交和受理未知均占位；完成或明确拒绝后释放。
PROVIDER_REQUESTS_PER_MINUTE|集群滚动一分钟内允许的新生成提交数，由 MySQL 提交意图记录统一计数；查询原任务不算新提交。
PROVIDER_IMAGE_INFLIGHT_LIMIT|图片供应商未决请求上限；归档、unknown/submitting/accepted 仍占用；与视频之和不得超过全局上限，0 暂停图片新提交。
PROVIDER_VIDEO_INFLIGHT_LIMIT|视频供应商未决请求上限；与图片之和不得超过全局上限，0 暂停视频新提交；原请求查询不受此门禁限制。
PROVIDER_IMAGE_REQUESTS_PER_MINUTE|图片供应商每分钟新提交上限；与视频之和不得超过全局速率，归档不释放额度；0 暂停新提交。
PROVIDER_VIDEO_REQUESTS_PER_MINUTE|视频供应商每分钟新提交上限；与图片之和不得超过全局速率；0 暂停新提交。
PROVIDER_ASSET_RECOVERY_PAGES|上传素材结果未知时，按每页最多 500 条扫描 UpDream 项目素材的最大页数，默认 20；只用于以内容哈希核对原上传，找到后复用原素材，达到上限则明确失败，禁止盲目重复上传。
PROVIDER_IMAGE_UNKNOWN_RELEASE_SECONDS|UpDream 图片原请求持续无法确认时，本地占位强制释放秒数，默认 3600；不证明远端停止或未扣费，不授权重提。
PROVIDER_VIDEO_UNKNOWN_RELEASE_SECONDS|UpDream 视频原请求持续无法确认时，本地占位强制释放秒数，默认 3600；确认仍在运行则重新计算未确认期限。
PROVIDER_AUDIO_UNKNOWN_RELEASE_SECONDS|UpDream 音频原请求未确认占位期限，默认 3600 秒；预留资源类型策略，不增加音频生成入口。
PROVIDER_MUSIC_UNKNOWN_RELEASE_SECONDS|UpDream 音乐原请求未确认占位期限，默认 3600 秒；预留资源类型策略，不增加音乐生成入口。
PROVIDER_TEXT_UNKNOWN_RELEASE_SECONDS|UpDream 文本原请求未确认占位期限，默认 1800 秒；预留资源类型策略，不增加文本生成入口。
DISCOVERY_MODEL_UNKNOWN_RELEASE_SECONDS|素材发现模型原请求未确认占位期限，默认 1800 秒；释放执行占位，保留原请求和账单未知证据。
CLUSTER_EXTERNAL_RECONCILE_SLOTS|集群外部请求后台对账线程总数，默认 2，按 Media Worker 部署数向下均分，余数保留；0 或本地份额为 0 时不启动对账请求。
EXTERNAL_RECONCILE_POLL_SECONDS|外部对账调度间隔，默认 5 秒；前次尚未退出且池满时不排队更多工作。
EXTERNAL_RECONCILE_REQUEST_SECONDS|单个原请求查询或沙箱原身份清理的总墙钟秒数，默认 20；超时回收整个子进程组。
EXTERNAL_RECONCILE_BACKOFF_SECONDS|同一原请求对账指数退避的最大秒数，默认 300；初始 30 秒，查询失败不发生成请求。
MEDIA_OWNER_CONCURRENCY|同账号同时运行的媒体任务数，生成和剪辑合计；不是每个进程各一份。
MEDIA_CLAIM_SCAN_LIMIT|一次媒体领取事务最多检查的调度队首候选数，默认 8；用于在候选被其他连接锁住时继续 SKIP LOCKED，不随十万级队列长度增长。
GENERATION_CONCURRENCY|单个生成任务内部同时处理的独立图片或镜头数；图片依赖完成后才放行子图，还受上游全局及域在途和提交速率约束。
MEDIA_CLAIM_SECONDS|媒体 Worker 的 MySQL 兜底领取间隔秒数，默认 2；提交、取消和任务结束会通过 Redis Stream 立即唤醒所有同类实例。Redis 不可用或通知丢失时，任务仍在 MySQL，并在此间隔内被发现；远端任务到期复查最多额外等待这一间隔。
DSH_CLAIM_SECONDS|导演 Worker 的 MySQL 兜底领取间隔秒数，默认 5；新轮次和前序轮次结束通过 Redis Stream 立即唤醒。Redis 不可用或通知丢失时，已入库轮次最多额外等待这一间隔。
REDIS_WAKE_IO_SECONDS|导演和媒体 Worker 的 Redis 通知连接与写入操作基础超时秒数。通知失败只影响立即唤醒，MySQL 兜底领取仍然有效。
REDIS_WAKE_STREAM_MAX|导演、媒体各自唤醒 Redis Stream 的近似最大条数；每个 Worker 独立读取，不消费或删除其他实例的通知。任务本体仍在 MySQL。
REDIS_WAKE_STREAM_TTL_SECONDS|导演、媒体唤醒 Stream 的过期秒数；不是任务有效期，过期或淘汰后由 MySQL 兜底领取恢复。
DSH_CANCEL_POLL_SECONDS|每轮导演对话检查取消请求和租约是否仍有效的间隔秒数。
MEDIA_LEASE_SECONDS|媒体任务及清理任务租约有效秒数；失效后允许其他 Worker 接管。
DSH_LEASE_SECONDS|导演对话租约有效秒数；用于防止同一对话被多个 Worker 同时执行。
LEASE_HEARTBEAT_SECONDS|运行任务续租间隔秒数；必须严格小于导演和媒体租约有效期。
SANDBOX_POLL_SECONDS|剪辑任务查询沙箱执行状态的间隔秒数。
GENERATION_LEGACY_POLL_TIMEOUT_SECONDS|仅旧工作区原生成任务的续查期限秒数，自媒体作业首次处理起算，必须大于查询间隔。
GENERATION_POLL_SECONDS|生成任务查询已受理上游状态的间隔秒数。
MEDIA_RETRY_SECONDS|媒体任务异常核对或恢复时延后再次处理的秒数。
MEDIA_COLLECTION_RETRY_SECONDS|结果回收失败后的重试间隔秒数。
MEDIA_COLLECTION_RETRIES|单个媒体任务结果回收允许的重试次数；不会重新生成一个新上游任务。
SANDBOX_CLEANUP_POLL_SECONDS|剪辑 Worker 检查待删除远端沙箱的 MySQL 兜底间隔秒数，默认 5；任务进入清理阶段时由媒体 Redis 通知立即唤醒。独立清理线程，不占媒体任务执行线程；Redis 不可用时最多额外等待此间隔。
SANDBOX_UNKNOWN_RELEASE_SECONDS|沙箱原分配无法核实时释放本地占位的期限，默认 3600 秒；提交时取该值与请求的 TTL 加供应商请求时限的较大者。到期仍未知记 expired_unknown，不等于远端已删除或退款，不自动重建。
SANDBOX_CLEANUP_RETRY_SECONDS|删除或回收沙箱失败后的重试间隔秒数。
CLUSTER_ENTRY_RPS|兼容旧配置保留；首页 Nginx 限流已回退，不再生效；首页与静态文件不占 API 业务额度。
CLUSTER_LOGIN_RPS|集群登录每秒请求预算；API 按进程数向下均分，在鉴权前用本地内存计数。
CLUSTER_REGISTER_RPS|集群注册每秒请求预算；API 按进程数向下均分，与登录和提交分别计数。某类速率小于进程数而分得 0 时，该类请求返回 503。
CLUSTER_SUBMIT_RPS|集群消息、确认审批、素材库导入、工作台操作及复制对话共用的每秒请求预算；API 按进程数向下均分，在鉴权前检查，不访问数据库或 Redis，不依赖 Nginx 限速。
CLUSTER_INGRESS_BURST|兼容旧配置保留；Nginx 限流已回退，不再生效；API 突发额度改用 CLUSTER_API_RATE_BURST。
INGRESS_IP_RPS|兼容旧配置保留；Nginx 的单 IP 写入限流已回退，不再生效；API 通过分类速率及 MySQL 账号任务额度保护提交。
ADMISSION_CACHE_SECONDS|可选 Nginx 缓存旧等待客户端的 API 内存可用提示的秒数；提示不查 MySQL 或 Redis，不保证提交成功。新客户端直接重试受保护的提交接口，不查询此提示。
SANDBOX_CAPACITY|集群 Agent/脚本剪辑沙箱占用上限；运行和尚未完成清理的占用均计入。
VISION_TIMEOUT_SECONDS|宿主机单次图片识别请求总时限秒数，默认 600；连接、上传、流式读取共用此预算，持续心跳不能无限延长。外层工具还须覆盖预处理和回传；不改变生图、生视频任务时限。
VISION_CONNECT_RETRIES|图片／视频理解在尚未发送任何请求字节前，DNS、TCP 或 TLS 连接临时失败时重新建连的次数，默认 2；共享原总时限，发送后结果未知时不盲目重提。
SANDBOX_TASK_SECONDS|单个沙箱任务允许执行的最长秒数。
SANDBOX_TTL_BUFFER_SECONDS|在任务执行时限之外追加的沙箱保活秒数，为核对和回收留余量。
SANDBOX_PREPARATION_SECONDS|沙箱从开始分配到完成依赖检查和运行文件写入的墙钟上限；到期后停止续租并回收旧沙箱。
SANDBOX_PREPARATION_RETRIES|确认模型尚未启动且没有副作用时，准备超时或可重试的分配、连接、依赖检查、输入传输失败后，回收原环境并在同一任务内创建新沙箱的最大次数。用尽后终态失败，导演不能自行另建任务，须等待用户明确要求重试。
SANDBOX_AGENT_RETRIES|沙箱模型已经启动后，明确没有任务结果、没有交付文件且错误属于脚本或无副作用临时模型错误时，在同一 execution、同一沙箱内自动调整的最大次数，默认 5；共享任务总时限与模型预算，产生交付或终态回执后立即禁止重试。
SANDBOX_SDK_KEEPALIVE_SECONDS|Media Worker 在载入沙箱 SDK 前设置的空闲连接保留秒数。0 禁止复用空闲连接。不会增加请求、延长任务期限或改变重试次数。
SANDBOX_PROVIDER_REQUEST_TIMEOUT_SECONDS|宿主 Worker 调用沙箱平台单个 SDK 请求的超时秒数；创建另以此值与准备剩余期限的较小者限制子进程总墙钟。
SANDBOX_MAX_INPUT_FILES|一个沙箱任务显式选择的去重素材文件数量上限，独立于每条消息的附件数量限制。
SANDBOX_MAX_UPDATES|单个沙箱任务允许追加的用户修改轮次数，默认 1000；达到上限后明确要求结束当前任务并新建任务，防止恢复时无界读取历史更新。
SANDBOX_MAX_INPUT_BYTES|一个沙箱任务选中的输入素材总字节数上限。
SANDBOX_CODE_TIMEOUT_SECONDS|沙箱内一次脚本或命令执行的超时秒数。
SANDBOX_DSH_TIMEOUT_SECONDS|沙箱内一次 DeepSeek 请求的超时秒数；与宿主机导演超时不同。
TEMPLATE_ORIGINAL_ENABLED|是否允许交付固定模板包中的原片，1 开启，0 关闭并隐藏对应选项。
SANDBOX_REQUEST_BUDGET|新沙箱任务创建时写入的模型调用次数上限，跨修订共享，含计数请求。
SANDBOX_TOKEN_BUDGET|新沙箱任务的加权 token 总预算，预检包含输入估算与最低输出预留，按回执结算。配置变更不重置在途任务。
SANDBOX_EVENT_BYTES|单个沙箱任务执行日志允许回收的最大字节数。
GATEWAY_MAX_REQUEST_BYTES|模型网关接收单次模型请求的最大字节数。
GATEWAY_CONNECT_SECONDS|模型网关连接上游的超时秒数。
GATEWAY_INSTANCE_COUNT|模型网关相同实例总数，入口连接预算按此值向下均分，余数保留。
GATEWAY_INFLIGHT_LIMIT|集群付费模型请求的本地在途上限，包含结果未知请求；SQL 准入锁在预留预算和请求身份前串行校验，扩容不放大。未知到期后释放本地占位，不代表远端终止。
GATEWAY_ENTRY_LIMIT|集群模型 HTTP 入口并发，按网关实例总数向下均分；在鉴权、读正文和 SQL 前拦截，无等待队列。
GATEWAY_BODY_SECONDS|单次模型请求正文接收的总时限秒数，超时前没有提交上游。
GATEWAY_TOTAL_SECONDS|模型上游连接、响应头、完整正文及下游发送的总墙钟秒数；持续心跳不能延长。
GATEWAY_MAX_RESPONSE_BYTES|一次模型响应的最大总字节数；网关与下发的沙箱桥接同时执行。
GATEWAY_DEEPSEEK_UNKNOWN_RELEASE_SECONDS|DeepSeek 模型请求未确认时保留本地占位的秒数，默认 1800；到期保留原请求身份和保守预算，禁止自动重发。
GATEWAY_CLAUDE_UNKNOWN_RELEASE_SECONDS|Claude 模型请求未确认时的本地占位期限秒数，默认 1800，可单独配置。
GATEWAY_CODEX_UNKNOWN_RELEASE_SECONDS|Codex 模型请求未确认时的本地占位期限秒数，默认 1800，可单独配置。
GATEWAY_READ_SECONDS|模型网关读取上游响应的超时秒数。
SANDBOX_GATEWAY_TIMEOUT_SECONDS|沙箱客户端等待模型网关响应的超时秒数。
GATEWAY_MAX_OUTPUT_TOKENS|网关允许单次模型请求预留的最大输出 token 数。
GATEWAY_DEFAULT_OUTPUT_TOKENS|模型客户端未指定输出上限时，网关使用的默认 token 数。
GATEWAY_DEEPSEEK_OUTPUT_TOKENS|沙箱 DeepSeek 请求使用的输出 token 上限。
GATEWAY_CACHE_READ_PERCENT|缓存读取输入 token 折算为预算 token 时使用的百分比。
GATEWAY_CACHE_WRITE_PERCENT|缓存写入 token 折算为预算 token 时使用的百分比。
DSH_PROXY_ENTRY_LIMIT|集群所有导演 Harness 的 HTTP 连接预算；每进程按 Harness 部署数向下均分，读取请求头之前准入。
DSH_PROXY_BODY_SECONDS|导演请求头和正文的总接收期限，慢字节不能续期。
DSH_WORKING_MEMORY_REFRESH_SECONDS|每轮启动及模型请求前刷新已提交工作记忆的预算，默认 15 秒；仅对象引用变化时下载，模型提交前失败关闭，SQL 同时沿用连接和读写超时。
DSH_PROXY_TOTAL_SECONDS|导演模型调用的总墙钟，覆盖请求接收、慢响应头、流式心跳及下游传输。
DSH_PROXY_MAX_RESPONSE_BYTES|导演模型响应的最大字节数。
DSH_MODEL_INFLIGHT_LIMIT|集群导演模型请求占位上限；已归档但未确认的原请求仍占位。
DSH_MODEL_REQUEST_LIMIT|单个实际消费输入最多模型尝试次数，明确拒绝的尝试也计入。
DSH_MODEL_UNKNOWN_RELEASE_SECONDS|导演 DeepSeek 原请求无法确认时释放本地占位的期限；不表示取消、退款或允许重发。
DSH_PROXY_MAX_REQUEST_BYTES|宿主机导演模型转发器接收单次请求的最大字节数。
DSH_PROXY_CONNECT_SECONDS|导演模型转发器连接上游的超时秒数。
DSH_PROXY_READ_SECONDS|导演模型转发器读取上游响应的超时秒数。
DSH_PROXY_WRITE_SECONDS|导演模型转发器向上游写入请求的超时秒数。
DB_CONNECT_TIMEOUT|新建 MySQL 连接的超时秒数。
DB_READ_TIMEOUT|一次 MySQL 读取操作的超时秒数。
DB_WRITE_TIMEOUT|一次 MySQL 写入操作的超时秒数。
DB_MAINTENANCE_LEASE_SECONDS|跨主机数据库停写屏障的租约秒数；维护进程异常退出后自动过期。
DB_MAINTENANCE_HEARTBEAT_SECONDS|数据库维护屏障续租间隔；必须小于租约的一半。
DB_MAINTENANCE_DRAIN_SECONDS|设置维护屏障后等待其他数据库连接退出的最长秒数。
UPLOAD_URL_TTL_SECONDS|对象存储签名上传地址的有效秒数。
DOWNLOAD_URL_TTL_SECONDS|对象存储签名下载地址的有效秒数。
OBJECT_STREAM_CHUNK_BYTES|API 流式传输对象时每个数据块的字节数。
OBJECT_TRANSFER_CONCURRENCY|单次 S3 传输内部的并发数；不是集群传输总并发。
OBJECT_TRANSFER_IO_QUEUE|S3 传输内部允许缓冲的数据块数量。
BOS_CONNECT_TIMEOUT|对象存储 SDK 的连接超时秒数。
BOS_READ_TIMEOUT|对象存储 SDK 的读取超时秒数。
BOS_RETRIES|对象存储 SDK 的最大重试参数；不改变任务准入额度。
TRANSFER_SECONDS|一次外部文件导入、导出或生成产物下载的总时限秒数。
TRANSFER_SOCKET_SECONDS|外部文件传输 socket 的超时秒数。
TRANSFER_MAX_REDIRECTS|外部文件下载最多跟随的 HTTP 重定向次数。
DOCUMENT_TEXT_BYTES|文档解析允许输出的最大文本字节数。
DOCUMENT_PREVIEW_BYTES|文档预览输出的最大字节数。
DOCUMENT_TIMEOUT_SECONDS|单个文档解析任务的超时秒数。
HEIF_TIMEOUT_SECONDS|HEIF 图片预览转换的超时秒数。
'''
DESCRIPTIONS=dict(line.split('|',1) for line in TEXT.strip().splitlines())
DESCRIPTIONS.update({
    'LIBRARY_SEARCH_CANDIDATES':'每次共享混合召回交给相关性校验和排序的候选上限，不加载全库。',
    'LIBRARY_SEARCH_PAYLOAD_BYTES':'查询先召回身份与大小，正文总量在远程读取之前受此预算限制。',
    'LIBRARY_SEARCH_DOCUMENT_BYTES':'单个索引检索正文的字节上限；超限拒绝构建，保留源素材和旧索引。',
    'LIBRARY_EMBEDDING_MAX_INPUTS':'集群全部模型累计可提交的向量输入数，0 关闭。计入失败或结果未知的原请求。',
    'LIBRARY_EMBEDDING_DIMENSIONS':'固定远程模型向量维度，变更需新建索引。',
    'LIBRARY_EMBEDDING_TIMEOUT_SECONDS':'单批远程向量请求的总秒数，查询还受检索剩余时间约束。',
    'LIBRARY_SEMANTIC_VOCAB_LIMIT':'每份共享语义编码器的冻结词表上限。',
    'LIBRARY_SEMANTIC_FEATURE_BYTES':'每篇语义训练文档的可搜索字段总字节上限。',
    'LIBRARY_SEMANTIC_BATCH_SIZE':'分块 LSA 每次读取的文档数，不加载整库矩阵。',
    'LIBRARY_SEMANTIC_PASSES':'全量基线中确定性子空间迭代次数。',
    'LIBRARY_SEMANTIC_STAGING_BYTES':'派生训练 SQLite 及索引的磁盘预算。',
    'LIBRARY_SEMANTIC_MODEL_BYTES':'不可变共享语义编码器的正文大小上限。',
    'LIBRARY_SEMANTIC_TRAIN_SECONDS':'单次特征暂存、LSA 索引计算和编码器归档的不可延长总期限。',
})


def scope(name, group):
    if name=='SANDBOX_SDK_KEEPALIVE_SECONDS': return 'Media Worker 每个 SDK 连接池'
    if name in {'INGRESS_INSTANCE_COUNT','CLUSTER_ENTRY_RPS','CLUSTER_INGRESS_BURST','INGRESS_IP_RPS','SSE_CONNECT_IP_RPS'}:
        return '兼容解析，不再限流'
    specific={
        'LIBRARY_EMBEDDING_MAX_INPUTS':'集群共享硬限制',
        'LIBRARY_EMBEDDING_DIMENSIONS':'集合冻结配置',
        'DISCOVERY_MODEL_INFLIGHT_LIMIT':'集群共享硬限制',
        'DISCOVERY_MODEL_REQUESTS_PER_MINUTE':'集群共享硬限制',
        'DISCOVERY_TIMEOUT_SECONDS':'每个发现任务累计期限',
        'SSE_OWNER_CONNECTION_LIMIT':'跨实例账号额度',
        'SSE_CONVERSATION_CONNECTION_LIMIT':'跨实例对话额度',
        'SSE_RESERVATION_GRACE_SECONDS':'每条 SSE 固定 SQL 预留',
        'SSE_RETRY_SECONDS':'SSE 拒绝响应',
        'SSE_CONNECT_IP_RPS':'每入口每来源 IP',
        'LOGIN_SESSION_SECONDS':'每个登录会话',
        'MAX_INPUT_FILES':'每条消息／每次剪辑请求',
        'MAX_MESSAGE_CHARS':'每条消息',
        'MAX_UPLOAD_BYTES':'单个上传或生成产物文件',
        'GENERATION_CONCURRENCY':'单个生成任务内部',
        'DSH_SUPERVISOR_SECONDS':'每个原生 Harness',
        'DSH_RESTART_MAX_SECONDS':'每个原生 Harness',
        'DSH_SESSION_CLOSE_SECONDS':'单会话控制 RPC',
        'DSH_TOOL_TIMEOUT_SECONDS':'每次导演工具执行／桥接',
        'DSH_TOOL_CORRECTION_RETRIES':'每个导演轮次／每个工具',
        'DSH_TOOL_TRANSIENT_RETRIES':'每个导演轮次／每个工具',
        'DSH_SCRIPT_PATCH_BATCH_SIZE':'每次原子剧本补丁',
        'SANDBOX_AGENT_RETRIES':'单个沙箱 execution',
        'VISION_TIMEOUT_SECONDS':'每次宿主机图片识别',
        'VISION_CONNECT_RETRIES':'每次宿主机图片／视频识别',
        'DSH_CANCEL_POLL_SECONDS':'每轮运行中导演对话',
        'DSH_LEASE_SECONDS':'每个导演对话租约',
        'DSH_CLAIM_SECONDS':'每个导演 Worker',
        'MEDIA_CLAIM_SECONDS':'每个媒体 Worker',
        'MEDIA_LEASE_SECONDS':'每个媒体或清理任务租约',
        'LEASE_HEARTBEAT_SECONDS':'每份运行中租约',
        'SANDBOX_PREPARATION_RETRIES':'单个媒体任务',
    }
    if name in {'GATEWAY_INFLIGHT_LIMIT','GATEWAY_ENTRY_LIMIT','GATEWAY_INSTANCE_COUNT'}:return '模型网关集群'
    if name in specific: return specific[name]
    if name in {'DSH_MODEL_INFLIGHT_LIMIT','DSH_PROXY_ENTRY_LIMIT'}: return '集群共享硬限制'
    if name.startswith('DSH_PROXY_'): return '单个导演模型 HTTP 请求'
    if name.startswith('REDIS_WAKE_'): return 'Redis 唤醒通道／Worker 通知连接'
    if name in {'CLUSTER_SSE_CONNECTION_LIMIT','QUEUE_DIALOGUE_LIMIT','QUEUE_GENERATION_LIMIT','QUEUE_EDITING_LIMIT','QUEUE_DISCOVERY_LIMIT','CLUSTER_DISCOVERY_CONCURRENCY','PROVIDER_INFLIGHT_LIMIT','PROVIDER_REQUESTS_PER_MINUTE','SANDBOX_CAPACITY'}:
        return '集群共享硬限制'
    if name in {'QUEUE_OWNER_LIMIT','MEDIA_OWNER_CONCURRENCY'}: return '跨实例账号额度'
    if name.startswith('CLUSTER_') or group=='Deployment': return '集群配置／按部署数计算'
    if name.startswith('BROWSER_'): return '浏览器页面'
    if name.startswith('LIVE_') or name.startswith('PRIORITY_'): return '共享 Redis 缓存／后台刷新'
    if name.startswith('EVENT_'): return '每次事件查询／每条运行中 SSE'
    if name.startswith('DSH_') and 'PROXY' not in name: return '导演 Worker／原生进程／轮次'
    if name.startswith('QUEUE_'): return '队列等待与重试'
    if group=='Ingress': return 'Nginx 入口'
    if group=='Admission audit': return '集群单份后台核查'
    if group=='Database and storage': return '单连接／单次传输或解析'
    if group=='Sandbox and model gateway': return '单沙箱任务／单网关请求'
    return '单任务／单进程调度'


def render():
    if set(DESCRIPTIONS)!=set(OPTIONS):
        raise ValueError('Documentation mismatch: '+str(set(DESCRIPTIONS)^set(OPTIONS)))
    out=['# 完整运行配置参考','',
         '本表覆盖 shared/runtime_config.py 中全部受类型和范围校验的控制参数。所有名称均加 `XIAOBAI_` 前缀；默认值来自代码，不等于线上环境覆盖值。',
         '', '同类型服务发布完全相同的配置。计数以集群进程或入口实例为单位；本地份额向下取整，余数不分配。新增参数必须同时补充本表解释，生成器会检查遗漏。',
         '', '时间参数的单位见说明；字节数为原始字节，token 不是字符数。环境文件变更后重启受影响的服务；Nginx 参数需要重新生成配置、执行 nginx -t 并重载。浏览器间隔由 API 下发，页面刷新后生效。',
         '', '配置加载顺序见 shared/configure.sh：MySQL 基础文件 → runtime.env → sandbox-agent.env → 对应服务 env → storage.env，后加载的同名变量覆盖前面的值。不要给同类型实例设置不同控制额度。', '']
    titles={'Agent policies and script writer':'子 Agent 配置与编剧','Local speech recognition':'离线语音与参考分析','Storyboard director':'分镜子 Agent','Admission audit':'准入独立对账','Maintenance bounds':'维护边界','Material library':'集中素材库','Deployment':'部署拓扑','API and browser':'API 与浏览器','Scheduling':'调度与会话生命周期',
            'API rates and legacy ingress':'API 速率与旧入口兼容项','Sandbox and model gateway':'沙箱与模型网关','Database and storage':'数据库、存储与解析'}
    for group, entries in GROUPS.items():
        out += ['## '+titles[group],'','| 参数（省略 XIAOBAI_） | 代码默认值 | 合法范围 | 作用范围 | 含义 |','| --- | ---: | --- | --- | --- |']
        for name,default,minimum,maximum,_ in entries:
            out.append(f'| `{name}` | {default} | {minimum}～{maximum} | {scope(name,group)} | {DESCRIPTIONS[name]} |')
        out.append('')
    out += ['## 校验和查看实际值','',
            '先加载对应服务环境，再运行：','', '```bash',
            'service=dsh-worker source shared/configure.sh',
            '.venv/bin/python -m shared.runtime_config --check',
            '.venv/bin/python -m shared.runtime_config --get DSH_WORKER_COUNT CLUSTER_DSH_HARNESS_COUNT CLUSTER_DIRECTOR_CONCURRENCY',
            '```','',
            '租约续租间隔必须小于租约时长，API 预留不能超过总请求额度，集群 Harness 总数不能小于启用的导演 Worker 数。所有配置的合法范围都在启动时校验。',
            '', 'SSE 租约须大于两倍续租间隔；浏览器异常退避基准须覆盖 SSE Retry-After，最大退避须覆盖基准；SSE 连接预算不能小于 API 进程数。SSE 名额与 API 请求处理额度独立。',
            '', '本文由 `PYTHONPATH=. .venv/bin/python scripts/render_config_reference.py` 输出。服务地址、模型选择及凭证等非数值配置见 [SERVICE_CONFIGURATION.md](SERVICE_CONFIGURATION.md)。', '']
    return '\n'.join(out)


if __name__=='__main__': print(render(),end='')
