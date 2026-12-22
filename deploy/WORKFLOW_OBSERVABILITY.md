# 每轮对话到结果交付的进度与日志

以一轮用户请求为主线，涵盖准入、导演处理、用户确认、图片识别、生图／生视频、剪辑、存储与交付。排队只指本系统的调度等待，不查询或推断外部供应商内部队列。

## 时间口径

- 未受理：浏览器收到 429／503 后保留草稿并等待重试，尚无服务器任务号。页面显示“等待提交”，不混入数据库队列时长。
- 系统排队：任务在 MySQL 创建后到 Worker 领取。queue_wait_ms 用数据库时间计算，不依赖不同 API／Worker 机器时钟；领取后冻结，不继续增长。
- 处理：领取之后到该任务结果提交，包括准备素材、识别／生成调用、等待外部结果、回收和保存。processing_elapsed_ms 是整项任务处理时长；暂停观察后换 Worker 不重置。
- Worker 尝试：单个进程执行一段任务的 duration_ms，timing_scope=worker_attempt；轮询可能只耗几毫秒，不能称为整项生成耗时。
- 用户确认：confirmation_wait_ms 单独记录，不算系统排队。workflow_elapsed_ms 从原始用户请求开始算到本次结果提交，包含此前确认等待及后台接续，主要用于日志分析。
- 旧任务缺少起始记录时保留空值，不编造 0 秒。

## 阶段与关联

| 环节 | 关键日志／事件 | 用户看到 |
| --- | --- | --- |
| 请求及重试 | http.server.end、http.admission.rejected、admission.rejected；client_message_id、trace_id、HTTP 状态、队列／账号／名额拒绝原因 | 正在发送，或等待提交；草稿保留 |
| 消息持久化 | turn.enqueued；queued_at、turn_id、root_turn_id | 已收到，系统排队 |
| 导演接手 | turn.start、turn.started；queue_wait_ms、processing_started_at | 系统排队多久、已处理多久 |
| 导演工具 | mcp.start/end；operation、target_job_id/run_id/approval_id/asset_id、duration_ms | 检索参考、整理方案等简短业务步骤 |
| 等待确认 | approval.required/decided；approval_id、confirmation_wait_ms | 等待你确认，确认后继续 |
| 图片／扫描文档 | file.read.phase、vision.start/phase/end；file_read_id、image_index/total、vision_request_id、模型、网关请求号、阶段耗时 | 第 3/5 张 · 正在准备／识别／分析（推理中）／整理结果 |
| 后台生成／剪辑入队 | job.enqueued、job.queued | 后台任务系统排队中 |
| 后台任务接手 | job.start、job.started、job.queue_wait | 排队时长冻结，开始显示已处理时长 |
| 本系统生成名额不足 | provider.capacity_wait；inflight 或 submission_rate、当前值、上限 | 已接手，正在等待生成名额；这是本系统的资源调度阶段 |
| 生图／生视频调用 | provider.submit.start/end、provider.wait.start/end；item_id、provider_job_id、单次调用 duration_ms、attempt_age_ms | 正在生成第几个镜头／图片，已完成几项，还有几项处理 |
| 视频检查 | 同样的 vision 阶段日志，视频进度写入 job.progress | 查看视频、分析画面、整理检查结果 |
| 多次观察／跨 Worker | job.phase、job.attempt.phase、job.deferred、job.execution_elapsed | 高层生成计时连续，短暂重建工作区不会把画面退回“刚开始” |
| 通用沙箱执行与修复 | sandbox.*、job.update.accepted、job.progress；任务、版本及根请求编号 | 准备输入、查看要求、准备执行方案、检查并交付；执行中按实际请求／工具显示助手响应、执行操作、读取内容、整理内容，以及操作次数、最近三项耗时、最近活动时间。无业务猜测、无虚构百分比；中间脚本错误留在日志，最终失败才显示失败原因 |
| 结果持久化 | object.put.start/end、artifact.prepared、job.result.prepared；资产、字节、校验值 | 保存结果、准备下载 |
| 结果事务成功 | Worker job.end status=completed；job.completed 事件、排队和处理时长 | 已完成、结果预览和下载，保留简短耗时 |
| 用户读取／下载 | http.server.end；conversation_id、asset_id、response_complete、response_bytes、耗时 | 预览／下载；失败可重试 |

prepared 日志表示正在准备结果，不代替事务成功。最终以 Worker 的完成状态及持久化完成事件为准。response_complete 仅表示服务器发完响应，不能声称用户已保存到本地；响应头 200 而正文中断时该标志为 false，错误另行记录。

## 有限阶段与前后关系

阶段由实际执行该工作的 Worker 上报，前端只把稳定阶段码翻译成用户文案，不根据时间、日志文本或文件名猜测进度。各类任务的正常主路径如下；恢复和明确重试可以进入旁路阶段，但不能把尚未完成的工作显示成保存或交付。

| 工作流 | 正常主路径 | 允许的恢复／等待旁路 |
| --- | --- | --- |
| 导演轮次 | initialization → session_restore（恢复时）→ working／实际工具步骤 → checkpoint | recovering；图片／文档读取使用独立的 preparing → inference → reviewing → completed 阶段 |
| 外部图片／视频生成 | workspace_preparing → processing_inputs → provider_capacity_wait（本系统名额不足时）→ provider_submitting → provider_accepted → provider_waiting → artifact_downloading → publishing | provider_status_unavailable 可回到 provider_waiting；accepted、unknown、submitting 任一仍存在或本轮已失败时，禁止进入 publishing |
| 通用执行沙箱 | sandbox_allocating → sandbox_probing → sandbox_input_transfer → agent_reading／agent_writing／agent_running／agent_activity → agent_checking → sandbox_collecting → publishing | sandbox_allocation_checking、sandbox_observation_retry、sandbox_retrying、agent_applying_update、recovering；agent_running 与 agent_activity 共用一个“正在执行任务”展示步骤 |
| 剪辑脚本 | sandbox_allocating → sandbox_probing → sandbox_input_transfer → sandbox_running → edit_analyzing／edit_transforming／edit_rendering／edit_checking → sandbox_collecting → publishing | 沙箱分配和观察旁路同上 |
| 视频检查 | workspace_preparing → processing_inputs → video_preparing → video_analyzing → video_inference → video_reviewing → publishing | 每个视频阶段携带明确的业务文案，不暴露模型、进程或脚本细节 |
| 结果保存 | publishing → job.completed | archive_retry 可回到 publishing；只有最终失败事件向用户展示失败原因 |

相同的 job 阶段、展示阶段、目标项、百分比、生成计数和用户文案完全相同时，Worker 不再写一条新的 `job.progress`，只记录 `job.progress.unchanged` 诊断日志。重试辅助路径也比较最后阶段后再落事件。阶段真的变化、目标项变化、百分比变化或完成／待处理数量变化时仍会立即发出进度。

浏览器收到纯 `job.progress`／`turn.progress` 更新时保留当前阅读位置；任务卡顶部是唯一的当前状态，步骤列表排除当前项，只展示此前阶段。新增导演回复、结果卡、确认门或终态等结构变化仍按原交互决定是否跟随到底部。相同媒体地址继续复用原 DOM 节点，因此进度刷新不会重载封面或重置视频播放。

沙箱准备超时或依赖检查等可重试准备失败，仅在 `side_effect_state=none` 且执行 ID 尚未生成时回收原沙箱，并在同一个 job 上按 `SANDBOX_PREPARATION_RETRIES` 有限重建。模型已经启动后不创建新沙箱或新 execution；若当前 execution 没有任务结果、交付目录为空且错误明确无外部副作用，则在同一沙箱内按 `SANDBOX_AGENT_RETRIES`（默认 5）调整执行方式。重试共享原墙钟、模型预算和 capability，产生交付／回执后立即停止。上限用尽后才发布失败回执，失败回执轮次的导演工具被硬性禁止自行新建沙箱任务，等待用户明确发起重试。

## 串联一轮请求

每个新用户消息是新的 root_turn_id；确认卡操作、后台任务、媒体回执接续均保留该根编号。原始 turn_id、origin_turn_id、job_id、provider_job_id、vision_request_id 和 asset_id 分别标识各层，不互相替代。业务幂等字段不变，关联信息保存在队列事件中，不参与授权或扣费判断。

用户另发消息查询／修改已有任务时，新消息拥有自己的根编号，通过 mcp 的 target_job_id 或 job.update.accepted 关联原任务。原后台任务的回执仍归创建它的根请求；会话恢复继续使用最新检查点，不因日志关联恢复旧状态。

常规日志不记录密钥、图片正文、提示词或推理内容。VLM 只统计流式片段／字符数量，收到真实推理片段才展示推理阶段。客户端不需要了解外部排队；等待外部响应属于已接手任务的处理过程。所有阶段保留原始开始时刻，重复事件、断线补历史、换图片及跨 Worker 恢复均不会错误累加或重置。

## 图片编号与 VLM

read_file 的 image_batch 只在已明确完整图片清单时声明，服务端逐项校验当前对话归属与图片类型，内容相同的别名去重。后续仍逐张调用，避免五张各 600 秒合成超长工具请求。已校验清单显示“第 3/5 张”；未知总数则显示“第 3 张”。每次读取有独立 file_read_id，换图重新计阶段时间。

图片、扫描文档及视频画面检查默认 qwen3.8-flash；图片 600 秒、视频 120 秒，输出和响应字节预算分别配置，见 CONFIGURATION.md。视频音轨仍做技术检查，不伪装成模型已听验台词。当前网关已验证图片颜色、数字及视频颜色顺序；小样本探测不等于所有复杂任务都有固定耗时。

## 日志实时性与资源边界

CLI 关键结构化日志边运行边输出，保留 emitted_at 原始时间；不等整个工具完成再集中打印。只转发允许字段，不逐 token 写 SQL；同一 VLM 阶段去重，长识别按 VISION_PROGRESS_LOG_SECONDS 采样。CLI stdout/stderr 总捕获受 CLI_MAX_OUTPUT_BYTES 限制；超限不盲目重新提交可能已经受理的生成。

日志仍写数据盘并轮转；进度事件沿用 Redis 唤醒与 MySQL 游标恢复。所有同类型服务使用相同配置，不分配实例专属阈值。

验证：test_vision_stream.py、test_image_review_progress.py、test_process_stream.py 验证真实 HTTP 分片、超时、截断、计数、保密、实时日志与取消；test_video_read_online.py 禁止异步 Worker 强制离线；真实 7 秒视频调用 qwen3.8-flash 返回 HTTP 200、741 个流式帧并在 27.79 秒完成，证据见 [视频理解真机结果](REAL_VIDEO_UNDERSTANDING_VALIDATION.json)。test_sandbox_security.py 验证 Harness 执行前必定进入用户可见的处理阶段；check_live_client.cjs 验证步骤时间线使用业务文案且不泄露内部阶段名，同时保持中间脚本错误隐藏；check_workflow_timing.py 在未提交的真实 SQL 事务中验证用户消息→确认→媒体入队／开始→暂停观察→换 Worker→完成→接续，全部根编号一致、排队／高层阶段时钟不重置；check_vision_progress_client.cjs 验证用户可见的队列、处理、图序号、生成名额和完成耗时；check_media_refresh.cjs 验证完整有限阶段均有非技术文案，连续进度更新不移动阅读位置、重载图片或重置视频；NormalComplexCases.test_terminal_job_event_carries_structured_reference 用真实 MySQL 验证相同进度及重试阶段只落一次，并验证生成任务的 publishing 终态门。

## 生成卡点和单任务查询

平台主状态沿用 queued、running、completed、failed、cancelled。running 只证明 Worker 领取，不能证明已发出或已受理。取消请求单列，最终取消由终态确认。细分阶段仅表示相应素材最后一次可证实的进度。多镜头同时执行时保留 item_id，不能把一镜的拒绝或成功扩大为整单结果。

| 阶段 | 含义与恢复 |
| --- | --- |
| workspace_preparing、processing_inputs | 准备工作区或处理输入。仍可在调用前停止 |
| provider_capacity_wait | 等待生成名额，未取得本次准入 |
| provider_submitting、provider_waiting_response | 准备提交或等待同步回执，均未确认受理 |
| provider_accepted、provider_waiting | 有原任务号，等待生成结果。只有真实回执能提供百分比 |
| provider_status_unavailable | 已受理，最近一次查询未取得进展，保留原身份 |
| provider_unconfirmed | 可能已受理，结果未知，禁止重复提交。迟到回执只追加原事实 |
| provider_rejected、provider_failed、provider_cancelled | 分别为未受理、生成失败、已确认取消，按单项展示 |
| artifact_pending | 已取得生成回执，等待处理结果 |
| artifact_downloading、artifact_verifying、publishing | 取回结果、校验文件、保存交付，未交付仍不能显示完成 |
| completed、failed、cancelled | 主任务终态优先。积分冻结、解冻和退回由原账单单独确认 |

SSE 与历史共用 job.progress。stage_started_at 取同一素材同一连续阶段的起点，切换素材保留各自起点，换阶段重新计时。旧事件缺失时以首次观察时间为准。原 phase_started_at 继续用于大阶段。任务详情只回传最新进度的白名单字段，状态读取不调用供应商。没有进度事件时显示排队或准备，不推断已经生成。

沿用 conversation → job 锁序、原租约、限量回执统计和事件去重。新发准备和未确认各增加至多一次阶段变更，恢复不重发。用户查询仅运行中的生成任务增加一条索引读取，按 ix_event_ref 的 conversation_id、ref_type、ref_id、is_deleted、kind 定位，seq 倒序 LIMIT 1。无批量回源、定时落库、DDL 或新 Redis 键。已有多实例 SSE 通过原事务提交后唤醒，旧版前端可继续读原字段。回退时保留事件和原任务身份。

多镜头汇总中 unconfirmed 是 pending 的子集，展示时分开计数。每个任务最多 100 个目标，每次最多读 301 行检查回执上限。浏览器最多保留 100 项和一个任务级起点。旧事件、重复事件或未知阶段不得触发新请求或显示内部文本。

升级前核对队列、租约、在途和备份，无结构迁移。轮换 API、媒体和导演进程，按[发布清单](../docs/checklists/deployment.md)发布不可变前端并切换 Nginx。核对健康、跨用户拒绝、资源内容和同类实例配置。回退时切回原静态目录及原代码，保留新增历史事件。验证用例见 check_generation_stages.py、check_provider_outcomes.py、check_vision_progress_client.cjs 和 check_media_refresh.cjs。
