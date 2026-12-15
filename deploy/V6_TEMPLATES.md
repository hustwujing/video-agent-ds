# V6 模板、编译与历史候选转换

本记录为候选验证，尚未执行生产导入、停服或付费生成。固定源和基线见 [V6 总计划](V6_SOURCE_MIGRATION.md)。脚本 [migrate_v6_source_data.py](../scripts/migrate_v6_source_data.py) 的 blueprints/run 子命令只写候选；apply-receipts 在维护屏障及完整备份后写不可变对象和 SQL，不调用供应商。生产写入尚未执行。

## 契约与恢复矩阵

| 环节 | 权威／身份 | 恢复与禁止事项 |
| --- | --- | --- |
| 源蓝图准备 | 原文件 SHA256、blueprint_id、文件路径 | 拷贝候选；原件不变；重复输出目录拒绝；失败包与字段写报告 |
| 严格加载 | V3 manifest、显式 files/world/cast/slot/shot 创作声明 | 文件名只允许离线以唯一标准文件补齐；缺创作字段拒绝，不生成动作、场景或 QC 意图 |
| 历史 Take 回填 | owner/conversation/kind/item/task_id 精确原 completed attempt | 唯一 job 可回填；既有冲突、未知受理、缺证据阻断；无 task_id 的本地导入保留但不伪造付费身份 |
| run 协议转换 | 显式指定源 schema/ruleset、原 JSON 摘要 | 保留全部 Take、选择下标、路径、计费估计、取消标记；协议改变标记原确认 stale，完整原授权保留在迁移历史 |
| 已运行 B、未提交依赖 A | 原 job/attempt/授权 | 离线转换不调度节点、不恢复取消；B 迟到完成只补原事实，A 禁止因格式转换重新运行 |
| 发布失败／进程退出 | 数据库备份、原包与候选摘要 | 保持停写；检查已发布版本后继续或空隔离库恢复；不能清空 checkpoint、active_run 或历史引用 |

## 实际源差异审查

逐函数源差异快照留于私有 `v6-core-function-review.diff`；不以直接覆盖源文件合并。

- loader：源 `_character_mismatched_dirs/_build_character_pack/load_character_pack/load_all_characters` 重构为单次目录索引。DS 已有精确素材视图与进程内目录索引，保留 ready/library 排序、owner 和不可变版本路径约束，不复制源无限可变目录缓存、旧 V1 角色归一化。
- shot_compiler：源 `estimate_dialogue_timing/_raw_video_rule/_format_staging_bible/_format_shot_blocking/_format_shot_beats` 已原样迁入；`build_qc_rubric/recompile_shot` 保留 DS 非人物槽、固定道具真实引用和无对白校验，源空间、节拍、无对白音频保护已在其中。
- orchestrator：源 `_resolve_video_routes/_resolve_prefer_route/_set_shot_options/_set_shot_directing_fields/_infer_research_visual_domain/_resolve_run_target_visual_domain/_make_research_image_character` 已原样迁入；`_resolve_slot_character_flexible` 保留 DS 精确素材失败语义。`init_run_plan/_init_free_create_plan` 使用独立 V6 run/ruleset，保留 DS 剧本协议及非人物槽；分镜方案从宿主精确版本注入，不接源本地 artifact 参数。`_recompute_summary/_patch_run_stage_unlocked/_apply_patch_stage_in_memory` 保留 DS 版本、确认和事务控制；不恢复源 confirm_script 旧分支。`_build_readable_shot` 保留每镜角色过滤，新增当前 Take 的有界 L0 摘要。
- catalog：源 `LocalCatalogProvider.search` 的 ref_token/slots 已迁入；修复空查询时注入 SQL/Milvus 文档仍访问空本地 `_blueprints` 的 KeyError，改读同一文档 full_metadata，不回源。
- overlays：保留已迁入的 HappyWan 45 秒主路、Wan 增强路由、图像别名及当前估价；本轮未再次改写配置。

L0 投影只公开 `tech_ok: bool|null`、固定 `semantic_reviewed:false` 和每类最多 16 条、每条 280 字符的 blockers/warnings。readable_shots 与当前 shot artifact 使用相同摘要；切换 Take 不继承旧 Take 的 L0。语义 QC 独立保留。

## 包与编译证据

23 套源包已逐文件大小/SHA 校验、严格加载，并通过实际 `init_run_plan(_persist=False)` 编译。默认变体原 43 镜展开 39 镜；所有计划在 HOST 100 镜上限内，未改小上限规避长蓝图。多数未换角包编译为 reuse，因此报价为 0 是原片复用语义，不作为免费生成证明。私有报告 `v6-blueprint-candidates/migration-report.json` 与 `v6-blueprint-compile.json` 保存逐包结果。

新测试使用真实编译器、估价、scope 摘要以及本地对象存储／CLI；不调用付费供应商。45 秒结构化 beats 保留到 prompt、主路 duration=45、报价按45秒；改变时长、prompt、prefer_route 或路由模型均使冻结 scope 失效。历史回填验证重复、缺失／歧义／归属冲突、原授权保存、取消保持与无 paid 身份的本地 Take。此证据不等于线上恢复、真实供应商可用性或十万并发认证。

## 离线发布接线门槛

1. 停全部写服务，检查 queued/running/provider unknown/sandbox cleanup；进入 `maintenance.offline()`，完整 snapshot，验证 SHA/行数并空隔离库恢复演练。不得调用旧 `migrate_shooting_v3.reset_runtime_protocol`，它会清空 checkpoint/active_run。
2. 源包运行 `python scripts/migrate_v6_source_data.py blueprints --source <复制的blueprints目录> --output <新的候选目录>`；只接受 ready=true 且逐包摘要与审查一致。旧包缺声明只从可证明原数据补齐；无依据的创作内容作为阻断，不填统一占位意图。
3. 包经 `materials.package_folder/upload_files` 在 SQL 事务外准备不可变对象，再按现有 `publish_item/record_release` 事务版本发布。保留 item_key/owner/ctime、历史 material_item_versions 和全部引用；旧会话继续绑定精确旧版本或显式转换后重新确认，不将 current_version 当作历史版本。
4. 对话以主键 keyset 每批最多10个读取；workspace/checkpoint 与原引用在同一业务事务 CAS 核验。对象读取／转换／写新对象在事务外。原 provider_attempts 按本批 conversation_id 有界批读、禁止逐 Take 查库；owner 从 media_jobs/对话精确批读绑定。导出形状必须包含脚本规定的 owner/conversation/kind/item/task/job/state；不能仅从 task_id 猜归属。
5. `run` 子命令要求显式源 schema/ruleset。它只完成无损协议标记与 Take 回填，不会重新编译旧创作输入。`apply-receipts` 核验旧 `script_doc/shot_spec` 符合最终 DS 合同；不符合者阻断，须另行审查转换。离线维护期间重新计算所有存量 run 的 generation_scope，同事务更新投影；使 SQL pending/approved approvals 失效，consumed 原账本保留，不得重签原授权。
6. 删除 generation_receipts 的 SQL fallback 后，`committed_result` 只匹配当前 `XIAOBAI_MEDIA_JOB_ID` 对应 Take，保持原 task_id/version/result。历史无标记不重用，不查询 provider_attempts；付费重提仍由原 attempt/provider 幂等账本阻止。上线前必须完成所有存量 paid Take 回填或明确阻断，不能把缺标记解释为可重新生成。
7. `apply-receipts --backup-dir <新备份目录> --source-schema <审查的旧schema> --source-ruleset <审查的旧ruleset> --batch-size 1 --pause-ms 100` 已接线真实 SQL 历史身份回填。只接受显式源格式和当前最终格式；最终 creative document 必须可由现行 script_confirmation 校验，缺字段阻断，不猜测补齐。每批最多10个conversation，provider evidence每批最多10000条，job按100个ID分块；没有逐Take SQL。每个conversation对象读取、编译摘要及上传在事务外，随后锁conversation并复核owner/workspace/checkpoint/mtime，再原子更新workspace、文件投影、generation/creative投影及准确的待用确认。consumed approvals及其scope/job身份保持原样。协议转换清空当前creative confirmed_hash，历史原授权仍保存在不可变旧对象和迁移历史。
8. 中途失败允许已有conversation原子提交；重跑从头校验全部原paid身份，已转换对象不重复写入。未挂接候选对象保留供恢复核验，不自动清理原件。checkpoint及active_run不清空，历史media_jobs/provider_attempts不改写。本工具处理当前conversation workspace内所有run_state；终态media_jobs.draft_workspace是历史证据，不切成当前执行入口。若未来要恢复该历史草稿，必须先单独迁移，不能复制回运行workspace绕过严格协议。
9. 源模板SQL版本化发布仍由总维护编排调用现有 materials 发布函数；本子命令不发布模板。生产历史盘点、实际旧script_doc形状覆盖、真实生产快照恢复和已取消任务线上核验尚待总发布。隔离演练不能替代生产迁移成功证明。

## 最终 V6 协议与全部存量 scope

唯一在线协议为 `video_agent.run_state/v6`，规则集为 `source@80c7105c79b6a9b68cd95278413183d276d0e36d`；`generation_scope` 的 targets.scope_protocol 和冻结 scope.version 均为 `6`。常量集中在 shared/generation_scope.py。run 加载与执行暂存拒绝缺失／旧 schema 或 ruleset；freeze 拒绝旧投影，matches 不接受旧冻结版本，job_scope 不把旧 consumed 授权恢复成 V6 执行权限。运行时没有双读旧协议、猜测旧输入或回退旧 scope 的分支。root 的 continuation/fingerprint 计算保持完整。

`apply-receipts` 对当前 workspace 中全部 run 重新校验原付费身份、编译 creative/generation 投影，包括协议已经是 V6 且 Take 已标记的 run。对话锁内以两条有界 IN 查询读取旧 generation/creative 投影，比较精确 targets/creative_hash/content_hash/plan_version；投影缺失或过期才同步。协议改变即失效待用确认并清空当前 creative confirmed_hash；新 scope 输入变化沿用原事务失效规则。旧 consumed scope/原 Take/取消标记/checkpoint/active_run 保留。已是 V6 但 scope 旧的 run 不重新上传相同对象；第二次全量回放校验原证据后无 SQL／对象修改。

生产只读预检另发现 V3 之前的 `video_agent.run_state/v1` 历史，其 `shooting_ruleset` 与 `plan_version` 均为空。该精确格式在 V5 已不可执行，旧 V4 backfill 已明确原样保留。V6 离线脚本沿用原历史保留规则：不改原对象／Take／workspace／checkpoint／active_run，不为其创建当前投影、付费身份或确认；报告单列 `historical_non_executable_runs_preserved`。只允许上述完整条件，其他未知格式仍拒绝。运行时仍仅接受 V6，无旧格式兼容分支。隔离 SQL 测试证明连续两次迁移所有原表摘要和原对象字节不变；不能用“保留历史”解释为历史方案已可执行。

另一些 V2 方案的原对象没有 `script_doc`，但旧 V4 backfill 已将准确剧本存入 SQL `creative_plans`。迁移每页批读这些原文档（每份至多49152字节、每对话至多100份），只在原 `plan_version` 与文档摘要一致时补入新不可变对象；不重新创作默认剧本。提交继续复用原 creative 查询核对版本、创作摘要、mtime，以及受49152字节限制的原SQL JSON SHA256；准备阶段与提交阶段使用相同MySQL JSON字符串表示，手工更改原文而保留mtime/摘要列也会阻断。记录须再次精确匹配conversation_id/run_id，防止同名方案跨会话误分组。变化即整笔回滚；原 consumed 授权、付费身份和旧对象不变，协议变化仍要求重新确认。缺少准确 SQL 原件、版本冲突、摘要错误继续阻断。

离线协议变更通过 `generation_scope.sync(invalidate_all=True)` 复用唯一的有界待用审批查询、素材引用释放与 `db.approval_invalidated_events` 批量事件，不再随后重复读取/修改审批。保留每卡事件和连续序号，避免逐卡三次 SQL；仅 pending/approved 被失效，consumed 所有列及scope/job身份原样保留。事件插入失败会一起回滚workspace、scope、确认及引用。

生产只读候选演练扫描325个当前对话：49份 V2 方案转换／投影校验通过、63份早期非执行档案保留，无失败；总读取约17.6MB。仅写本地私有候选，未写生产 SQL 或远端对象。这是分批分时预检，不是一致性快照，不能代替停写后完整备份、CAS 与重新核验。证据 `.data/source-migration/v6-production-run-readonly-audit.json`。隔离原SQL剧本回填、CAS冲突及原档案保留等9项通过，旧记录／对象摘要及重复执行均核验。

初始分页 SQL 在传输 workspace/checkpoint 之前用 OCTET_LENGTH 和 CASE 限制每个 JSON 为 32 MiB；超限直接阻断。每个对话至多100个 run，因此投影查询和事务修改有上限。对象 I/O 和 creative/input 摘要计算均在锁外；只在维护屏障下执行，仍使用 owner/workspace/checkpoint/mtime CAS 阻止未预期写入。

`scripts/backfill_v4_scripts.py` 已退役为历史 V4 专用工具，固定识别旧 `video_agent.run_state/v2` 与 `ai-tool@744439a9693f28f090b7d88bc9bbdfa88a6d4bc3`，不导入当前 V6 ruleset 常量，明确拒绝 V6。V6 总维护不得调用该工具或 `migrate_shooting_v3`；尤其禁止旧工具清空 checkpoint。新的数据库 DDL 由总维护编排单独执行，本脚本不维护 schema。

资源边界：每 JSON 32 MiB、每包10000文件/2GiB、每次1000包、每 run 100镜/10000 Take，原件 hash 分块1MiB。离线批量导入不增加在线查询；catalog 修复使用已返回元数据，L0 摘要有固定输出上限。本轮未改变准入、Redis、队列或租约，不宣称已验证十万用户容量。


## 严格回执与 SQL 隔离演练

shared/generation_receipts 的 committed_result 仅按当前 media_job_id 选择持久 Take，缺标记不回源SQL；reuse_completion 不再给缺失／不同job的旧Take贴上当前身份，直接阻断。这同时影响图片与视频Worker的完成回收，不改变provider请求账本或提交额度。

历史证据查询使用 `ix_provider_conversation`、jobs `uk_media_id`、conversations `PRIMARY` keyset；真实MySQL EXPLAIN已验证所选索引。固定页上限约束返回/应用内存，不将小夹具的执行计划冒称生产历史扫描成本或十万并发性能。没有新增DDL或Redis操作。

真实隔离MySQL、实际对象文件和 maintenance.offline 演练覆盖双conversation批量、重复转换、checkpoint/active_run/文件投影保持、CAS冲突、事务内故障回滚、owner冲突、旧协议确认失效与consumed身份保存、中途退出边界后的重跑，以及完整snapshot到空隔离库restore摘要一致。进程退出边界为故障注入，未向生产发信号。测试 `tests/test_v6_source_data_migration.py`；原回执回归 `tests/test_generation_receipts.py`。私有日志为 `.data/source-migration/v6-receipt-sql.log`。

本轮联合执行30项通过：候选与迁移15项、原回执5项、取消及接续10项。取消/接续使用真实隔离MySQL和FFmpeg、供应商替身，未发现原Take身份冲突或重复提交。原回执测试的两个函数替身同步接收executor新增original_attempts关键字，业务断言保持。编译/规范检查及git diff --check通过。

最终 V6 协议追加联跑32项全部通过：迁移18项（含7项真实隔离 SQL）、scope12项、图片／视频 fatal 原任务已受理兄弟回收2项。新证据覆盖旧协议拒绝、旧 scope 不能重新签名、旧 consumed 原样保留且不能执行、当前 V6 run 的旧 scope 重建不重传对象及重复零写；日志 `.data/source-migration/v6-final-protocol-focused.log`。此前取消／接续联合回归也通过。此处 SQL 为测试新建并销毁的隔离库；未执行生产模板发布或数据迁移。

退役历史工具追加验证：5项 V4 历史隔离 SQL 回归通过（原对象、已确认／未确认、未知格式拒绝、最终投影恢复），日志 `.data/source-migration/v6-retired-backfill.log`；另1项明确证明 V4 backfill 拒绝 V6 且不重写源字节。最终 py_compile、规范链接检查与 git diff --check 通过。

逐条SQL复核：conversation页读为PRIMARY范围扫描、每页最多10行；provider批读指定ix_provider_conversation且最多10001行，超界拒绝，不能静默截断歧义证据；media_jobs使用uk_media_id分块100个身份，缺失或跨owner/domain/run证据拒绝。CAS先锁唯一conversation，再调用既有workspace_projection/script_confirmation/generation_scope，后者沿用既有approval与材料引用锁序。对象下载/上传、JSON转换、摘要计算均在SQL事务外。离线每个conversation至多100个run、每run100镜/10000 Take；run对象总字节每conversation64MiB。维护屏障丢失由db连接与commit前require_offline检查阻断。不存在远程付费重试或Redis唤醒新增路径。


## 最终 SQL 剧本证据复核

`creative_evidence` 每页最多10个唯一对话，一次批读；最多1000行加1超界探针，单会话超过100个原文档直接阻断。SQL在返回正文与计算原文摘要前使用 `OCTET_LENGTH <= 49152`，大正文不传给客户端也不在锁内哈希。归属、run_id、版本号、`script_confirmation.prepare` 的原创作摘要在对象转换前复核；原SQL正文的SHA256及mtime作为提交CAS。提交复用已有creative批读，不增加逐文档SQL或锁内对象I/O。

真实MySQL隔离夹具含1010份creative文档，其中1000份属于未请求会话、10份分别属于本批10个会话。实际迁移查询 `EXPLAIN` 为 `range / uk_creative_plan / key_len=128 / rows=10 / Using index condition; Using where`，未使用FORCE INDEX；仅返回准确10份文档。该证据证明此次有界批读访问路径，不冒充生产规模估计或线上并发性能。

完整22项回归（其中10项真实隔离SQL）验证：早期档案逐字节保留；缺原件、跨会话/跨run、版本/摘要不一致在对象写入前拒绝；原文手工改变但mtime/版本/摘要列保持原值仍被CAS拒绝；重复对话页、11对话页、49152字节超界、单对话101文档拒绝；批量审批事件故障使整个事务回滚；成功后每个待用审批恰好一个失效事件，consumed所有原列不变，取消及原Take身份不丢失。原已通过的snapshot/restore、分页中断恢复及重复零写仍在全套内。私有证据 `.data/source-migration/v6-source-migration-final-review-digest.log`；生产未写。

生产停写转换建议固定 `--batch-size 1 --pause-ms 100`：每个完整批次处理完后，在页读取和每个 conversation 的 CAS 事务均已退出时暂停，再取下一页。`--pause-ms` 默认100毫秒，范围50–5000；`--batch-size`范围1–10。参数在维护/备份入口前验证；失败页直接抛错，不睡眠或继续下一页。暂停期间维护屏障仍保持，不能误认为允许生产恢复写入。每个会话 workspace/checkpoint 分别最多32MiB，batch-size1避免10会话最坏640MiB元数据页；对象逐会话准备和原版本CAS不变。轻量隔离替身测试 `OfflinePacing` 验证边界、实际 sleep 调用位置与失败立即停止；这不替代原真实SQL回滚和备份恢复测试。
