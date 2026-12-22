# V6 接续与 45 秒真实供应商验收入口

直连版本按原规格先核查路由和价格。当前可售的 4 秒静音文生视频不能替代 45 秒原片或 5 秒父片加尾帧接续。未开放时在创建用户和首次付费前终止，原付费目标不计通过。恢复只核对平台的原审批、扣款、请求、Take 和对象摘要，不能从历史供应商账号恢复。开放新规格前还需重新核对真实请求和接续字节的采集契约。

## 直连原件与证据映射

| 已退役接口 | 当前取证和拒绝条件 |
| --- | --- |
| `generation_inputs.prepared/restore` 的命令、临时参数文件和原件索引 | 服务器用 `shared.direct_snapshot.encode` 将受限计划写入 `media_jobs.payload._direct_snapshot`。恢复时单独取原审批摘要，按目标调用 `decode_one`。重新授权读取对应原件，逐项核对绑定、版本、摘要和字节。缺原件、跨目标或摘要不符拒绝新发。 |
| `generation_channel` 子进程文件描述符 | 宿主按原批次、作业和目标构建执行身份，适配器直接构造请求。并发目标共享只读快照，禁止通过子进程、外部地址或传入参数恢复。只查已发原单时 `recover_one` 可核对元数据，不授权重发。 |
| `video_policy.original` 回读命令推断审核输入 | 视频审批绑定 `direct_plan.video_policy_key`，从审批输入和引用身份重算。拒绝记录不能授权新的请求。 |
| Take 上的旧参数引用和提交提示词 | `direct_takes` 写入原作业、平台请求键、模型、路线与提示词。作业及目标重算请求键，受理与费用仍核对独立原单。 |

`test_generation_inputs` 和 `test_generation_channel` 离线核查快照边界及并发隔离。`v6_video_acceptance.frozen_parameters` 用同一批准快照重建视频协议请求，与传输层捕获的原始请求逐字节比对，只输出长度和摘要。模拟传输不证明真实受理。历史 `wire_evidence` 只用于保全日志的离线复核，不作为直连证据。当前真实入口仍要求原单和完整产物字节核验，不得以较短规格或离线样本替代上述付费目标。此次移除旧恢复入口不新增数据库结构和部署配置。

## 切换前的历史记录

以下记录仅用于追溯旧验收结果，旧命令不能用于本次直连验证。

切换前接续子镜 Case 已复用唯一原父 Take 完成真实供应商核验、自有清理及独立过程审查，外层 1 passed、0 failed、0 needs_review；首次父查询失败的原报告保留。45 秒独立付费 Case 的唯一原请求已完成，实际时长 45.041667 秒、全文件解码与清理通过；过程因日志轮转和观察上限仍为 needs_review，[保全字节分页复核](V6_DURATION45_OFFLINE_REVIEW.md)已完成，有限范围内 0 错误，但原 stdout 等缺口使整体仍为 needs_review。既有 `duration_audio` 的 22 秒结果不能覆盖 45 秒；隔离接续回归的受控供应商也不能作为真实云可用性证据。

入口为 [run_real_v6_video_acceptance.py](../tests/run_real_v6_video_acceptance.py)，辅助检查为 [v6_video_acceptance.py](../tests/v6_video_acceptance.py)。只复用原测试账号、严格确认、`Tools.approval`、`media.submit` 和 `provider_attempts`，不增产品队列、供应商路由或配置。原 [Canary](../tests/run_real_generation_domains.py) 新增可选准确目标与报价上限；原调用默认行为保留。

## 两个独立 Case

| selector | 真实提交上限 | 必须核验 |
| --- | --- | --- |
| `v6_real_video_continuation` | 无父产物时父、子各一次；合格原父产物时仅子一次 | 原父 shot/Take/version/task/media job、源对象 SHA、0.08 秒尾帧、尾帧对象 SHA、供应商图片引用实际下载 SHA、提交前持久 receipt、原子产物完整解码 |
| `v6_real_video_45_seconds` | 一个原视频请求 | 原 SQL request key/task、实际 CLI 请求参数 `duration=45`、单 primary 路由、原供应商 task 查询返回的文件与原 Take 字节相同、整个文件解码和实际时长；禁止用拼接、变速后的 assembly 替代 |

45 秒时长容差固定为小于 1 秒，沿既有媒体验证精度；本地 FFmpeg 合成 45 秒文件仅用于测试验证器，不算供应商通过。视觉连续性、台词/音质等内容质量仍需人工核查。

源尺寸 ≥320 且无 alpha 时，生产尾帧 helper 返回原提取文件。已单独用真实 640×360 FFmpeg + 隔离 MySQL 复现旧路径不存在错误；root 修复使用返回的实际路径后，完整接续 9 项业务与独立过程通过，保留原 320×240 padding、原任务恢复、重入以及 B 完成后取消禁止新 A 的边界。它们仍标注上游受控，不是这两个真实供应商 Case。

## 执行前提与命令

默认 `plan` 完全离线，不读 SQL、不建账号、不调用模型/供应商：

```bash
PYTHONPATH=.:tests .venv/bin/python tests/run_real_v6_video_acceptance.py plan --case continuation
PYTHONPATH=.:tests .venv/bin/python tests/run_real_v6_video_acceptance.py plan --case duration45
```

`start` 只允许在维护结束、对应部署及真实媒体 Worker 就绪、本轮已授权的针对性测试范围内，由操作者显式配置本次总预算上限后执行。使用正确应用运行环境、原供应商账号/团队、对象存储和已安装 CLI；不使用迁移 root 账号运行。必须包含当前 `XIAOBAI_DATA/logs/media-worker.log` 共享角色日志，另提供实际 INFO 生成调用证据所在的日志（同一文件无需重复）。本入口只支持本机共享角色日志部署：入队前核对 `MEDIA_WORKER_COUNT` 与全部媒体 runtime PID、原 supervisor/child 启动身份、真实命令代码及进程环境中的共享 DATA/角色/实例数，缺失或不一致直接拒绝；不把本机清单当跨主机证明。路径不能重复；采集在入队前固定 inode/偏移。需先部署 [INFO 生成调用证据](V6_GENERATION_WIRE_EVIDENCE.md)。若缺少原实际 invoked 及 accepted 记录，不能仅凭准备参数声称已发送，也不为补证据重放原请求。

```bash
# CREDIT_CEILING 是操作者显式配置的本次总报价上限，不是默认建议额度。
# WORKER_LOG、CLI_LOG 必须指向本次真实服务原日志；输出使用全新私有路径。
umask 077
XIAOBAI_RUN_PAID_MATERIAL_SHOOT=1 PYTHONPATH=.:tests:dsh-worker:experiments/video-agent \
  .venv/bin/python tests/run_real_v6_video_acceptance.py start --case duration45 \
  --output "$AUDIT_DIR/duration45.json" --max-credits "$CREDIT_CEILING" \
  --process-log "$WORKER_LOG" --process-log "$CLI_LOG"
```

接续替换 `--case continuation`。未提供合格父产物时计划明确为两次新请求；只缩窄编译所得的 primary 路由，不换模型或缩短时长，不提供自动 fallback。若原 primary 不支持准确时长，真实产品错误保留，不能以短片替代。

准确复用使用 `--parent-journal PATH --parent-shot EXACT_ID`，并在离线 plan 中同样声明该路径。接受两种明确形状：原 journal 的唯一已完成父目标，或原有序两镜计划中仅父目标已提交完成、子目标仍为原 pending。只接受原自有 `real-material-*` 测试账号、未归档会话、原有效导演租约、原运行人工轮次、一个准确父镜头、completed job/provider/单 Take、原不可变对象及原供应商查询返回字节。单镜追加子时，metadata-only 工作区的本次 snapshot 与原 manifest 合并，保留原视频、尾帧及所有 Take 的不可变对象引用；不能把只 hydrate 的 JSON 清单当成整个工作区。常规原两镜恢复则完全不调用编译、不改 workspace、路由或原父 Take：要求 journal 的 planned_targets 精确为原父/子顺序，jobs 仅一个 completed 父 job；原 child 仍 pending、continue_from 精确父镜头、仅原 primary 路由，且无 Take、请求、回执或产物痕迹。事务内复核原 workspace 指纹，所有审批历史（含软删除/invalidated）必须只有该父 consumed 审批并绑定原父 job；所有媒体历史必须只有该父 completed job。任何额外意图、取消、替换身份或有界查询哨兵都拒绝。子产物核验还从准确父文件独立重新提取尾帧，不能只相信数据库里两个相同的 hash。历史普通用户、删除后的 Case、失效租约、多镜模糊匹配、未知/失败任务均拒绝；不会扫描业务会话猜父产物。父 journal 旁创建排他的 `.continuation-claim`，失败也保留，防同一父 journal 被重复 start。无合格父产物时停止，必须重新明确规划新父生成，不能静默增加费用。

新计划编译时先读取会话中实际的图像和视频设置，传入 plan-init 后再限定主路由。报价后核验唯一目标、主模型和准确时长，批准前在锁内复核工作区指纹和取消标记。

历史夹具若因报价补齐模型设置而复制出两个完全相同的备用路由，原恢复会在创建子审批前拒绝。仅对该拒绝可在原 `--parent-journal` 基础上显式指定 `--previous-child-journal PATH` 和新的私有输出。原 claim、父 journal 摘要、父 job、审批、夹具、原上限、已验证父回执、准确错误及零子意图均须吻合。排他创建一次性 `.recovery-claim` 并同步落盘。重新核验原父文件和供应商回执，要求父子三路编译参数完全一致且仍为冻结的 5 秒模型。只移除原 pending 子的两条重复备用路由，保留父 Take、原主路由和其他对象。锁内复核工作区、原活动运行、模型设置及全部审批和任务历史后原子更新投影。保留所有历史文件，重复、未知、取消、失租或任何额外意图均停止，恢复失败不得再次提交。

`start` 的输出文件必须不存在，原审批意图先 fsync；取得原 job 后再次 fsync。报价超过剩余总上限时，原 pending 意图保留，**不会批准或提交**。每阶段前复核自有 owner、租约和全部有界原任务；父失败或未决不进入子阶段。原父与子分两次准确授权，子冻结已完成父 Take。

## 恢复矩阵

| 中断点 | 持久事实 | 允许动作 | 禁止动作 |
| --- | --- | --- | --- |
| 报价超限或授权前停止 | 原 pending approval 和意图 | 检查原意图；无自动提交 | 更换路径绕过总预算 |
| submit 已提交、journal 尚未写入 job | 原 approval_id，原 SQL dedupe/job | 人工按准确 approval/会话定位原 job；入口明确停下 | 重跑整个 start 或猜测未提交 |
| 供应商 unknown/超时、本地退出 | 原 journal/job/request/task | `observe` 只查询已知原 SQL/task 与下载原结果 | 重提同镜、换路由、自动开始尚未提交的子镜 |
| 供应商完成但下载/校验失败 | completed 原 task 和原文件引用 | 重做原结果只读验证 | 重新生成视频掩盖文件错误 |
| 原两镜父已完成而校验入口中断，子从未提交 | 原失败 journal、原父 job/Take、未改动的原 pending child | 先 observe 原父；独立新 journal + 排他 continuation claim，复核唯一原父审批/任务后仅审批提交原子镜 | 重发父、重编译原计划、复活 consumed 授权、绕过取消/额外 child 意图 |
| 已完整验证 | 原对象/Take/receipt/journal | 准确自有协议关闭轮次/引用/租约，enqueue 原会话并只读等待原后台删除；原 journal 保留 | 调用全局删除队列顺带处理其他会话 |

```bash
PYTHONPATH=.:tests:dsh-worker:experiments/video-agent \
  .venv/bin/python tests/run_real_v6_video_acceptance.py observe --case continuation \
  --output "$AUDIT_DIR/continuation.json" \
  --observation-output "$AUDIT_DIR/continuation-observation-01.json"
```

若只有父目标完成，observe 不会把两目标业务结果改成成功。操作者在原失败 journal 上显式使用 `start --case continuation --parent-journal "$AUDIT_DIR/continuation.json" --parent-shot shot_01 --output "$AUDIT_DIR/continuation-child.json"`，并仍提供新 child 的总报价上限及完整日志参数，才允许上述严格单子镜恢复。原 journal 不改写；新 journal 保存原 SHA、reused_parent 和恢复工作区指纹。它是新子镜的一次明确授权，不是原父重试。

每次原 task 查询回复先以新 UUID 文件保存到该输出旁的 `.provider-receipts/` 私有目录，单份最多 512 KiB、文件 0600、fsync 文件和目录；journal 引用其原字节数/SHA。公开失败诊断只包含 ok、固定状态分类和原 task 是否匹配，不输出 URL、提示词或响应正文。查询仍仅一次、有界超时，无自动重试；未确认、错误、缺结果或错 task 一律拒绝。

恢复后若全部原目标已实际核验，可单独收尾：

```bash
PYTHONPATH=.:tests:dsh-worker:experiments/video-agent \
  .venv/bin/python tests/run_real_v6_video_acceptance.py close --case continuation \
  --output "$AUDIT_DIR/continuation-observation-01.json" \
  --observation-output "$AUDIT_DIR/continuation-close-01.json"
```

独立 close 仅证明该次自有收尾，不会补造旧执行日志或自动升级旧 needs_review。未知、运行中、失去原人工租约身份、原 director/turn 已请求取消、存在其他会话或非本次 callback 时事务拒绝，零状态修改；不取消普通已受理任务。

`observe` 不运行任务物料 pin 写操作、不续租、不审批、不入队、不写 provider 状态；只写新的 `--observation-output` 私有核验报告，保留原 journal 和首次失败。缺 job 的原提交窗口不自动猜测恢复。它不会追认未采集的历史过程，始终保留过程待核查。

## 证据和边界

内部独立 `ProcessCollector` 从原日志偏移收集字节、原行 SHA、SQL身份与实际工具调用边界。收尾重新读取媒体池来源清单；实际 PID/启动时间/命令或实例数发生变化、无法读取时记 `worker_pool_coverage_not_certified`，不以部分日志声称无重复提交。清单最多 512 runtime 文件、64 个媒体 supervisor，单进程环境读取 128 KiB且不落盘凭证，原清单受理前先写 `media-pool-before.json`，结束的前后对照写私有 `media-pool.json`。共享日志轮转仍由原 collector 独立判缺口。最多 8 个日志源、4 MiB 原始附加日志预算；缺失、轮转、截断、实际错误、未知结果均不冒充完成。外层统一 runner 还必须以相同顺序 `--process-log` 独立重读同一组源；不能只信子脚本最终 JSON。日志中的实际 generate 调用参数哈希和 accepted task 必须同原 job/request key；原参数字节摘要、时长、引用摘要及顺序逐项核对，准备好的 params 文件单独不算已发送证据。采集到的是实际 CLI 执行边界，不宣称看到了供应商服务器内部 HTTP 实现。历史缺失诊断或引用被脱敏而无法核对时仍待核查。

参数校验分两步。先按原始 job、request_key、镜头及 primary 路由读取供应商账本与 Take 一致的 generation_input_ref，走现有有界恢复通道。核对模型、提交提示词和工作区参数内容，保留工作区文件自身的长度与摘要。再按 generation_inputs.prepared 的冻结格式计算 CLI 参数预期字节，与真实调用日志的长度和摘要逐项匹配。保留数组顺序、值类型和 UTF-8 文本，禁止使用带缩进的工作区文件摘要代替实际提交摘要。缺少归档、错绑或不符均不得通过，不能据此重发原请求。

工具模式为 `direct_tools`，使用明确授权的人工测试导演；不冒充 LLM 自主选工具。成功路径默认执行准确自有收尾：仅在本次原 job 全部 completed、无未决 provider、无异常 sandbox 分配且原人工身份仍匹配、原 director/turn 没有取消标记时，事务内完成原人工 turn、释放素材引用、释放原租约并 enqueue 准确自有会话。仅取消 payload、dedupe、origin turn、owner、run、kind、completed job 均匹配的未消费 queued 媒体续办；普通任务、运行中续办和无关 callback 一律拒绝。之后仅按本 cid 有界观察原后台删除完成，再归档唯一自有测试账号，不调用全局 `process_one`。后台未完成或显式 `--retain-fixture` 时保留 `owned_fixture_retained_cleanup_not_certified` 和 needs_review；成功收尾且其他原始过程证据齐全才允许通过。

原工作区最多 256 文件/1 GiB；单视频最多 512 MiB；每个原镜头至多 8 个图片引用，各 20 MiB；下载沿原有受限传输期限。ffprobe 90 秒、全文件 FFmpeg 180 秒，输出各 256 KiB，超时回收子进程组。真实供应商等待沿既有 2400 秒上限，不扩大产品容量。SQL仅测试会话准确主键/索引查询，无 JOIN；媒体使用 `uk_media_dedupe` 按 dedupe_key LIMIT 5，单 job provider 使用 `uk_provider_request` 按 request_key LIMIT 3，未决供应商四个精确 state 范围各 LIMIT 1 合为单次 UNION，轮次强制现有 `ix_turn_conversation` 按 sequence_id LIMIT 9，账号会话按 owner 索引 LIMIT 2，收尾列表带越界哨兵；最多两个新媒体任务，不代表十万到达容量验收。

## 本地验证与登记建议

`tests/test_v6_real_video_acceptance.py` 覆盖离线 plan、付费门槛、私有 journal、准确子目标/报价超限前拒绝、原身份/unknown/重复请求、22 秒替代拒绝、缺失/脱敏 wire 证据、原 Take/尾帧 hash、真实 45 秒全文件 FFmpeg 解码、真实编译器时长与接续图，以及两个自有真实 service_runner 子进程的共享日志来源/退出检测，本轮共 20 项（含 2 项显式隔离 MySQL）。它是离线契约与本地依赖验证，不登记为两项付费成功。[隔离收尾 SQL 测试](../tests/check_v6_video_fixture_cleanup.py)另验证真实 Redis/SQL 的 unknown/在途拒绝且零修改、替换租约/账号、原 director/turn 取消不可改写完成、准确与无关回调、原后台删除、独立连接竞争、回滚和素材 active/retained 分离；17 条新只读语句均实际 EXPLAIN/ANALYZE，六表各 10000 行历史（媒体/轮次/供应商同 cid、会话同 owner）用于查计划，不当作用户容量。原 state IN 扫描计划与首次失败保留，修订后的等值 UNION 对照记录在私有证据。最终 11 项真实隔离 SQL/Redis 测试全部通过；实际同 cid 大量历史下媒体/轮次分别只读取 5/9 行，同 owner 会话只读取 2 行，所有新只读语句无全表/全索引扫描、无排序。首次取消注入把 DATETIME 列误写为 bool 的夹具失败日志保留，修正为真实 NOW/NULL 后精准复测及完整回归通过；没有据此改产品取消语义。

两个 selector 已登记为 `RM-V6-REAL-VIDEO-CONTINUATION-001` 和 `RM-V6-REAL-VIDEO-45S-001`，`fidelity=end_to_end_no_mock`、`execution_class=exclusive`、`requires_env_values={XIAOBAI_RUN_PAID_MATERIAL_SHOOT:1}`。策略引用辅助文件 `POLICY`，`agent_required=false`。执行还要求测试专用 `XIAOBAI_REAL_VIDEO_MAX_CREDITS` 与 `XIAOBAI_REAL_VIDEO_PROCESS_LOGS`（JSON 路径数组）；仅在缺相应 CLI 参数时读取，仍无默认预算或日志猜测。实际输出必须使用全新私有路径。登记状态不代表执行结果；首次接续入口原查询未能确认父任务完成，原报告仍失败且该次未提交子镜。首次查询未保存回复，原因不能推测为字段分层问题；之后原 task 只读查询返回 flat data.status=completed 与准确原 task_id，仅证明对应查询状态。最新接续子镜与独立 45 秒任务的结果见下文；本地验证不计为真实云通过。

### 原两镜恢复的新增 SQL 证据

`resume_pending_child` 只新增两个只读查询：审批按 `uk_approval_dedupe(conversation_id,dedupe_key)`，媒体按 `uk_media_dedupe(conversation_id,dedupe_key)`，均准确 cid、按 dedupe_key 排序、LIMIT 3 哨兵，不按 run_id 过滤后遍历同会话历史；取出的标量 run_id/consumed_job_id 必须与原 journal 精确相等。只允许唯一父行，因此其他 run 的历史也拒绝，不误判不存在子意图。原会话 fence 先锁会话，随后只读两个列表；无新写 SQL、网络、对象或大 JSON 进入事务。

隔离随机自有库每表同 cid 10,001 行实测：EXPLAIN 使用对应索引 ref 访问；EXPLAIN ANALYZE 索引 lookup 与 LIMIT 均实际 rows=3/loops=1，无排序或全表/全索引扫描。估算 rows=9001 不是实际扫描量。证据私有 `.data/source-migration/v6-video-entry-review/resume-sql-plans.json`；业务反向验证额外/软删除/invalidated 审批、错 run/原消费 job、原 director/turn 取消均拒绝且不改原记录。本轮仅隔离测试与一次原 task 只读查询，没有生成新云任务或修改生产 SQL。

### 只读 observe 的原素材绑定与失败记录

原 `4787921` 入口在集中素材模式下用空 context 恢复 portable JSON，触发“尚未绑定精确素材版本”，尚未查询供应商；原失败日志保留，不将此设施错误算供应商异常。observe 现在只读取原 turn 的 active task refs，复用 `attach_task_refs`/`bound` 在自有临时目录绑定原 item/version（不读无关 current-release marker）；不调用会写入引用的 `pinned_task`，不继承当前会话版本、不建立引用、不续租。缺失原引用或版本撤销明确拒绝，不能自动换成新版本。

`lease_package` 可初始化有界本机 SQLite/包缓存、读取原对象及取得本地文件锁；它的 SQL cache-status reporter 只有配置 `_node` 后才会上报，因此独立 observe 入口在创建视图前强制确认 reporter 未配置，否则拒绝。原 task/版本/撤销读取复用既有 SELECT；没有新增 SQL、配置或产品调用。临时目录在查询前已受 context 管理；初始化失败、退出及 hydrate 失败关闭原包 FD、删除本次 view 与 metadata 临时目录。包缓存是可重建本地派生内容，不改原任务、供应商状态或对象原件。

新观察文件在查询前记录原 journal SHA256、`observation_only`、未完成状态和零新提交；清除复制来的旧 `verified/business_passed/error` 判定。无论成功或异常都保存本次状态、准确阶段及已验证原 job/task 身份。已知素材阻断记录固定原因及 package_count/reporter_configured；原供应商完成判定保留安全 `ok/status/task_match`，未知状态只写固定分类。其他异常只记录异常类型、阶段与最多 8192 字节诊断前缀 SHA256/长度/截断标志，不保存异常正文或签名 URL；该摘要不是服务日志哈希。原 journal 字节不变，单次观察完成也不补造原过程证据。

`test_v6_video_observation_binding.py` 使用开启 `XIAOBAI_LIBRARY_SYNC_ENABLED=1` 的真实本地包缓存、文件租约、ObjectStore 和 portable metadata hydrate；SQL 边界是拒绝所有非 SELECT 的离线夹具，不冒充真实 MySQL/云验证。覆盖准确版本不随 current revision 变化、缺引用/撤销/reporter 拒绝、异常清理、实际 workspace 接线和失败报告隐私/原 journal 保留。相邻离线视频契约共同回归，不执行生产 observe、不查询供应商、不新建云任务。

### 2026-12-15 真实执行记录

- 接续新 journal：私有 `.data/real-machine-results/v6-continuation-verified-8698d41d31444d89bb91b3b771062114/continuation.json`，SHA256 `523760f5b954354e55fede0122187de30a9ec6def744d3f8f95333ebe0c15f21`。恢复模式 `original_pending_child_without_recompile`，仅原子目标 `shot_02`；父 375、新子 375，累计 750，没有父重提。新子 job `2a96de4b2fac43708bc1b15cd2d023ac`，provider task `c9677acd-b1df-5675-907d-4aecf20bc444`。原任务完成与身份、产物完整解码、原父/尾帧/实际供应商引用字节摘要均通过，business_passed/cleanup_complete 为 true，process_review passed、0 errors、4 tool events。
- 独立外层 `runner.json` SHA256 `54b348393d6194f2269325c532d64cba63711b7f755143ad718acc068e9d3bb7`，1 passed、0 failed、0 needs_review。该次内层 journal 顶层 passed 未更新，仍为初始 false；已确认为继承的默认字段未更新；入口修复仅影响未来报告，要求 business_passed=true、cleanup_complete=true、process_review.status=passed 且无本次执行异常才置 true。新增 3 项聚合测试与相邻 28 项离线回归全部通过，覆盖业务/清理/过程失败、needs_review、collector/cleanup 异常；不改写旧文件、不仅凭业务成功放行。外层 code_commit 为空（部署目录独立于 Git），版本以本次发布归档和逐文件摘要关联，不补造旧报告字段。
- 接续执行使用产品修复 `b8f9e45`；其完成后同步已推送的凭据前置检查 `74906a4`，818 个受管文件匹配、九服务健康、同类型实际配置摘要一致，未重启未变化的 Worker。原父观察中验收凭据漏加载的失败与修正后的同 task 只读成功分别保存，未重复生成。
- 45 秒新 journal：私有 `.data/real-machine-results/v6-duration45-verified-27f650a34d324331bbdef17b404ea99a/duration45.json`，运行版本 `74906a4`。唯一 job `b33d388d584646149a844acbd947ead1`、duration=45、报价 3375、上限 4000；原 provider task `7778d128-fe40-52ec-ad1e-fec53916a2ce` 已 completed，business_passed/cleanup_complete 均 true，产物 45.041667 秒，全文件解码通过，SHA256 `5f2c128ab55e171b185ff9df71a5d23e253696c32c67250a8e95421780bb41ca`。不追加备用路由或第二次生成。原 journal SHA256 `af19744d8df13954fc5f70dbd0523c323ee5e65f9a2d885af8521cdfee19f759`，runner SHA256 `5fb344452518389fc1099fd09fd65a5104dbb20f8e2fc4c11c84361e64198ae5`。内外过程均 needs_review，外层 0 passed/0 failed/1 needs_review；2547274 字节未超 4 MiB，但 4096 观察耗尽、日志轮转导致后继原 job.end 未纳入原采集，三项原验证断言仍 not_checked。四源原区间及后继已私有保全，逐源 SHA 匹配；后继含截止前的唯一原任务完成事件及另外 4 条截止后记录。旧报告不改，[离线分页复核](V6_DURATION45_OFFLINE_REVIEW.md)已另出 needs_review 报告，17 页、7457 条保全范围内 0 错误、7 项断言成立，但原 stdout 等完整性缺口仍保留；不能仅凭最终视频把过程改为 passed。

上述接续结果是 direct_tools 人工授权测试，不冒充主导演自主工具选择；视觉连续性仍须内容验收。原首次接续失败、历史缺证据及其他真机失败不被本轮通过覆盖。
