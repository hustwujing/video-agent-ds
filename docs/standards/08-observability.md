# 8. 日志、进度与可观测性

## 结构化日志

使用 `shared.telemetry.event()` 输出单行 JSON。事件至少包含时间、service、pid、event；按场景绑定：

- `trace_id`、`request_id`、`client_message_id`
- `conversation_id`、`turn_id`、`root_turn_id`
- `job_id`、`provider_job_id`、`execution_id`、`approval_id`、`asset_id`
- `kind/status/phase/error_code/error_phase`
- `duration_ms` 与明确的 `timing_scope`

日志字段使用稳定名称。不要在 message 字符串里拼一段无法聚合的半结构化信息。

## 生命周期事件

每个异步对象至少有：

- `*.enqueued/queued`：事务已提交。
- `*.start/started`：Worker 已领取，记录 queue wait。
- 阶段变化：只在实际阶段变化或固定采样周期记录。
- 外部 `submit.start/end`、`wait.start/end`：带原远端 ID 和单次耗时。
- `*.result.prepared`：结果准备完成但业务事务尚未提交。
- `*.end`：最终事务成功后的唯一终态日志。
- cleanup start/end/retry：资源回收独立记录。

终态判断以数据库状态与完成事件为准，不能用“最后一条日志看起来成功”代替。只读轮询必须保留尚未结束的任务身份，不能将创建主键顺序视作完成顺序；同一快照读取活动集、新增行和原未终态行，持久检查点与积压分页均须有界。归档但尚未终态的历史行退出待观察集合，不能伪造完成；已归档的实际终态仍可核对。

## 时间口径

- 使用数据库时间生成 queued/started/finished 的跨实例业务时间。
- 单进程耗时使用 monotonic clock。
- `queue_wait_ms` 首次领取后冻结；恢复和轮询不重算。
- `processing_elapsed_ms` 跨 Worker 连续；`workflow_elapsed_ms` 关联原始 root turn。
- `worker_attempt duration_ms` 只能描述当前尝试。
- confirmation wait、外部等待和系统排队分别记录，不互相冒充。

## 用户进度

- 进度事件必须是有限状态集合，前端有对应的非技术化文案。
- 阶段由实际执行工作的 Worker 上报，前端只做稳定码到文案的映射；禁止根据等待时长、日志字符串或文件名推测阶段。
- `publishing` 只表示外部工作已终态且结果正在持久化；仍有 accepted/unknown/submitting 工作或本轮已失败时不得上报。
- 重复阶段通知不得重置“本步骤耗时”；阶段必须单调推进，恢复时允许进入明确 recovering/retrying。
- 对用户可见字段完全相同的重复进度在数据库事件前去重；纯进度刷新必须保留浏览器阅读位置。
- 多项任务显示实际 item index/total、completed/pending；未知总数不编造。
- 外部系统无法提供队列/推理区分时显示“正在等待服务返回”，不要猜测。
- 已配置的视频理解默认必须真实调用；只有真实异常才显示外部请求失败并回退关键帧。显式离线测试必须标明“离线检查”，不能冒充外部服务不可用。
- 不逐 token、逐帧或每 0.5 秒写 MySQL；流式阶段做内存去重和按配置采样。
- 中间脚本错误保留后台事件，终态成功时前端不展示。
- 文件交付型沙箱的模型正文、内部路径、FFmpeg 参数和校验明细只进入内部诊断／终态执行摘要；用户任务卡只展示已核验文件、友好阶段和导演总结。`result_mode=text` 才把模型正文作为 `job.text` 交付。
- 音频结论按证据分层：`has_audio`、非静音和音量只证明技术音轨存在；只有真实 ASR 引擎与非空转写才能称为“实听”、断言具体台词或匹配率。画外音和内心独白不检查人物口型同步。
- 导演自由文本在发布前执行统一内部元数据边界检查；包含仓库实体 ID、运行／任务字段名、portable path token、宿主或沙箱绝对路径的句子／行不进入用户事件。该规则按命名空间生效，不按用户、模板、角色、会话或故障样本文案特判；原始输出只保留在私有受控 trace。
- 用户可见的分辨率、横竖屏、时长、字幕数和文件数必须来自当前产物的结构化回执或技术验收字段；禁止凭模型记忆填写、交换宽高或引用旧版本元数据。
- 通用沙箱不得套用“处理画面和声音”等固定业务步骤；只按实际模型请求和工具生命周期展示有限的活动类型、次数和耗时。不能解析脚本或模型推理猜测业务进度。
- 活动快照只含受控类型、内部去重编号和计数／时长；最近明细最多三项，宿主校验并剥离额外字段。未知总量不显示百分比；最近活动时间只是事件新鲜度，不代表任务必然正常。
- 完整快照复用已有进度事件与历史恢复，连续批次合并写入；本地计时不制造周期 SQL。迟到活动不得覆盖验收或终态，旧修订和乱序事件不得覆盖新操作；旧运行时没有明细时明确提示，不在线替换已下发脚本。

## HTTP 与流式响应

`api.observability.TraceMiddleware` 记录 route、method、status、response bytes、response complete 和 client disconnected。

- 200 但正文中断必须 `response_complete=false`，不能算成功下载。
- 上传/下载保持流式背压，观测层不能为记录正文把全文件读入内存。
- DEBUG 捕获有 64KiB 边界、轮转和 24 小时清理；正常 INFO 不捕获请求正文。
- SSE 记录连接准入、游标、重连和释放，不逐 heartbeat 写数据库日志。
- SSE 配额投影只由准入路径的独立单键事务创建；释放与过期回收只按统一顺序锁已有投影，避免唯一键初始化与释放并发产生锁升级死锁。
- SSE 准入在独立单键事务中初始化配额；离线重建后没有权威 reservation 的软删除 key 必须原子恢复为零计数。已有有效 key 的计数必须原样保留，不能用恢复逻辑清零活动连接或掩盖有效投影漂移。

## 保密和存储

- `telemetry.scrub()` 必须覆盖 authorization、cookie、password、secret、credential、signature、API key、token 和带查询签名 URL。
- 常规日志不记录图片/视频正文、完整 prompt、模型推理内容和用户文件内容。
- 异常栈对外只给文件名/行/函数的受控摘要；原始异常也要先 scrub。
- 日志、诊断、PID、缓存全部位于数据盘；使用 `service_runner.py` 轮转，不写 systemd journal 大量正文。
- 不提交日志和私有故障样本到 Git。

## 必须可观察的容量指标

- API 各请求类拒绝数、并发和处理 P95。
- MySQL 活跃连接、控制预留、锁等待、慢查询。
- 各队列数量、最老等待、每分钟完成量和账号公平性。
- SSE 当前连接、拒绝、租约回收和重连率。
- Worker lease 恢复、重试、清理积压和沙箱残留。
- 对话删除作业的 `provider_reconciliation_pending` 表示原供应商请求仍待核对；监测延迟时保留作业游标、原 request/task ID 及外部在途占用，不能报告为删除完成。归档未决记录仍占额导致的拒绝需要原请求对账，不清零、不自动重提。
- 供应商在途、提交速率、unknown/collection failure。
- Milvus revision lag、Indexer leader/standby、构建时长和校验失败。
- 素材缓存 bytes、预留、下载、错误和 GC。

当前阶段表和日志口径详见 [工作流可观测性](../../deploy/WORKFLOW_OBSERVABILITY.md)。

归档且未终态的导演/媒体身份退出活跃 pending 时，必须单独输出一次 `archived_unfinished` 异常及原状态；创建页积压时用独立有界身份集去重，不得静默丢弃或伪造完成。导演 `interrupted` 属于失败终态，必须纳入增量失败报告。旧检查点已经跳过的历史需按已保留证据追查，不能声称新字段能还原全部过去。

沙箱中间命令失败的首条及最近 8 条脱敏诊断保留于内部任务状态，按 execution 的事件 sequence/revision 定位；监控读取元信息或针对异常有界读取诊断。任务最终成功不等于中间失败证据应被清空；原始诊断不进入用户事件和常规日志。

文件验收必须逐项保留原用户交付条件，实测数据来自重新打开最终文件；执行回执 completed、摘要或缩略图不等于内容语义验收。针对一个疑点的补充检查不得遗漏原要求，未验证或证据矛盾的条件必须说明，不能把局部通过概括为全部合格。按实际文件类型选择检查方法，不强制解码任意附件；检查和同任务修复继续受原时长、模型调用、输出字节及准入预算约束，不自动重提已结束的用户任务。
