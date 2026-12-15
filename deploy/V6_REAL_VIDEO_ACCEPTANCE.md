# V6 接续与 45 秒真实供应商验收入口

当前仅完成测试入口与离线契约验证，**没有执行这两项付费 Case**。既有 `duration_audio` 的 22 秒结果不能覆盖 45 秒；隔离接续回归的受控供应商也不能作为真实云可用性证据。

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

`start` 只允许在维护结束、对应部署及真实媒体 Worker 就绪、本轮已授权的针对性测试范围内，由操作者显式配置本次总预算上限后执行。使用正确应用运行环境、原供应商账号/团队、对象存储和已安装 CLI；不使用迁移 root 账号运行。必须包含当前 `XIAOBAI_DATA/logs/media-worker.log` 共享角色日志，另提供 CLI 参数诊断实际所在的日志（同一文件无需重复）。本入口只支持本机共享角色日志部署：入队前核对 `MEDIA_WORKER_COUNT` 与全部媒体 runtime PID、原 supervisor/child 启动身份、真实命令代码及进程环境中的共享 DATA/角色/实例数，缺失或不一致直接拒绝；不把本机清单当跨主机证明。路径不能重复；采集在入队前固定 inode/偏移。若原服务没有 CLI DEBUG 参数诊断，不能仅传普通日志声称参数已验证，也不能由本脚本修改服务配置开启它。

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

准确复用使用 `--parent-journal PATH --parent-shot EXACT_ID`，并在离线 plan 中同样声明该路径。只接受原自有 `real-material-*` 测试账号、未归档会话、原有效导演租约、原运行人工轮次、一个准确父镜头、completed job/provider/单 Take、原不可变对象及原供应商查询返回字节。子产物核验还从准确父文件独立重新提取尾帧，不能只相信数据库里两个相同的 hash。历史普通用户、删除后的 Case、失效租约、多镜模糊匹配、未知/失败任务均拒绝；不会扫描业务会话猜父产物。父 journal 旁创建排他的 `.continuation-claim`，失败也保留，防同一父 journal 被重复 start。无合格父产物时停止，必须重新明确规划新父生成，不能静默增加费用。

`start` 的输出文件必须不存在，原审批意图先 fsync；取得原 job 后再次 fsync。报价超过剩余总上限时，原 pending 意图保留，**不会批准或提交**。每阶段前复核自有 owner、租约和全部有界原任务；父失败或未决不进入子阶段。原父与子分两次准确授权，子冻结已完成父 Take。

## 恢复矩阵

| 中断点 | 持久事实 | 允许动作 | 禁止动作 |
| --- | --- | --- | --- |
| 报价超限或授权前停止 | 原 pending approval 和意图 | 检查原意图；无自动提交 | 更换路径绕过总预算 |
| submit 已提交、journal 尚未写入 job | 原 approval_id，原 SQL dedupe/job | 人工按准确 approval/会话定位原 job；入口明确停下 | 重跑整个 start 或猜测未提交 |
| 供应商 unknown/超时、本地退出 | 原 journal/job/request/task | `observe` 只查询已知原 SQL/task 与下载原结果 | 重提同镜、换路由、自动开始尚未提交的子镜 |
| 供应商完成但下载/校验失败 | completed 原 task 和原文件引用 | 重做原结果只读验证 | 重新生成视频掩盖文件错误 |
| 已完整验证 | 原对象/Take/receipt/journal | 准确自有协议关闭轮次/引用/租约，enqueue 原会话并只读等待原后台删除；原 journal 保留 | 调用全局删除队列顺带处理其他会话 |

```bash
PYTHONPATH=.:tests:dsh-worker:experiments/video-agent \
  .venv/bin/python tests/run_real_v6_video_acceptance.py observe --case continuation \
  --output "$AUDIT_DIR/continuation.json" \
  --observation-output "$AUDIT_DIR/continuation-observation-01.json"
```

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

内部独立 `ProcessCollector` 从原日志偏移收集字节、原行 SHA、SQL身份与实际工具调用边界。收尾重新读取媒体池来源清单；实际 PID/启动时间/命令或实例数发生变化、无法读取时记 `worker_pool_coverage_not_certified`，不以部分日志声称无重复提交。清单最多 512 runtime 文件、64 个媒体 supervisor，单进程环境读取 128 KiB且不落盘凭证，原清单受理前先写 `media-pool-before.json`，结束的前后对照写私有 `media-pool.json`。共享日志轮转仍由原 collector 独立判缺口。最多 8 个日志源、4 MiB 原始附加日志预算；缺失、轮转、截断、实际错误、未知结果均不冒充完成。外层统一 runner 还必须以相同顺序 `--process-log` 独立重读同一组源；不能只信子脚本最终 JSON。日志中的实际 generate 命令、参数和 accepted task 必须同原 job/request key；准备好的 params 文件单独不算已发送证据。采集到的是实际 CLI 执行边界，不宣称看到了供应商服务器内部 HTTP 实现。签名图片引用被原诊断脱敏而无法逐项核对时明确待核查。

工具模式为 `direct_tools`，使用明确授权的人工测试导演；不冒充 LLM 自主选工具。成功路径默认执行准确自有收尾：仅在本次原 job 全部 completed、无未决 provider、无异常 sandbox 分配且原人工身份仍匹配、原 director/turn 没有取消标记时，事务内完成原人工 turn、释放素材引用、释放原租约并 enqueue 准确自有会话。仅取消 payload、dedupe、origin turn、owner、run、kind、completed job 均匹配的未消费 queued 媒体续办；普通任务、运行中续办和无关 callback 一律拒绝。之后仅按本 cid 有界观察原后台删除完成，再归档唯一自有测试账号，不调用全局 `process_one`。后台未完成或显式 `--retain-fixture` 时保留 `owned_fixture_retained_cleanup_not_certified` 和 needs_review；成功收尾且其他原始过程证据齐全才允许通过。

原工作区最多 256 文件/1 GiB；单视频最多 512 MiB；每个原镜头至多 8 个图片引用，各 20 MiB；下载沿原有受限传输期限。ffprobe 90 秒、全文件 FFmpeg 180 秒，输出各 256 KiB，超时回收子进程组。真实供应商等待沿既有 2400 秒上限，不扩大产品容量。SQL仅测试会话准确主键/索引查询，无 JOIN；媒体使用 `uk_media_dedupe` 按 dedupe_key LIMIT 5，单 job provider 使用 `uk_provider_request` 按 request_key LIMIT 3，未决供应商四个精确 state 范围各 LIMIT 1 合为单次 UNION，轮次强制现有 `ix_turn_conversation` 按 sequence_id LIMIT 9，账号会话按 owner 索引 LIMIT 2，收尾列表带越界哨兵；最多两个新媒体任务，不代表十万到达容量验收。

## 本地验证与登记建议

`tests/test_v6_real_video_acceptance.py` 覆盖离线 plan、付费门槛、私有 journal、准确子目标/报价超限前拒绝、原身份/unknown/重复请求、22 秒替代拒绝、缺失/脱敏 wire 证据、原 Take/尾帧 hash、真实 45 秒全文件 FFmpeg 解码、真实编译器时长与接续图，以及两个自有真实 service_runner 子进程的共享日志来源/退出检测，共 13 项。它是离线契约与本地依赖验证，不登记为两项付费成功。[隔离收尾 SQL 测试](../tests/check_v6_video_fixture_cleanup.py)另验证真实 Redis/SQL 的 unknown/在途拒绝且零修改、替换租约/账号、原 director/turn 取消不可改写完成、准确与无关回调、原后台删除、独立连接竞争、回滚和素材 active/retained 分离；17 条新只读语句均实际 EXPLAIN/ANALYZE，六表各 10000 行历史（媒体/轮次/供应商同 cid、会话同 owner）用于查计划，不当作用户容量。原 state IN 扫描计划与首次失败保留，修订后的等值 UNION 对照记录在私有证据。最终 11 项真实隔离 SQL/Redis 测试全部通过；实际同 cid 大量历史下媒体/轮次分别只读取 5/9 行，同 owner 会话只读取 2 行，所有新只读语句无全表/全索引扫描、无排序。首次取消注入把 DATETIME 列误写为 bool 的夹具失败日志保留，修正为真实 NOW/NULL 后精准复测及完整回归通过；没有据此改产品取消语义。

两个 selector 已登记为 `RM-V6-REAL-VIDEO-CONTINUATION-001` 和 `RM-V6-REAL-VIDEO-45S-001`，`fidelity=end_to_end_no_mock`、`execution_class=exclusive`、`requires_env_values={XIAOBAI_RUN_PAID_MATERIAL_SHOOT:1}`。策略引用辅助文件 `POLICY`，`agent_required=false`。执行还要求测试专用 `XIAOBAI_REAL_VIDEO_MAX_CREDITS` 与 `XIAOBAI_REAL_VIDEO_PROCESS_LOGS`（JSON 路径数组）；仅在缺相应 CLI 参数时读取，仍无默认预算或日志猜测。实际输出必须使用全新私有路径。登记状态不代表执行结果，这两项仍为 `not_run`；本地验证不计为真实云通过。
