# 云端工具包与测试收尾修复

> 2026-12-14 更新：直接脚本执行链路已按用户要求移除；本文保留历史证据，当前执行协议见 [沙箱 Agent 唯一路径](SANDBOX_AGENT_ONLY.md)。

## 根因及证据

持续观测发现 7 条已归档且仍为 queued 的媒体回调，追查为两个真实阶段测试账号产生的 3 条和 4 条回调。测试通过人工导演租约直接驱动媒体任务，未验收导演回调消费；旧 cleanup 仅检查媒体运行状态与 provider 未决，直接软删除父会话并启动批量归档，绕过 API 对活动轮次的删除保护。归档器保留原 status，因而出现已删除但 queued 的历史记录。原记录、媒体结果及失败日志继续保留，没有恢复或重提历史任务。

其中第二次测试的 edit_script 真实失败：云端 `edit_kit` 缺少 `require_input`，原沙箱日志为 AttributeError。本地 `experiments/video-agent/core/sandbox_kit/edit_kit.py` 已实现接口，但实际 `shared.edit_runtime.bundle()` 打包的是 `edit-worker/edit_kit.py`，此前只修了前者。旧“已统一双端接口”的报告已明确更正；早期全量通过不证明后来新增调用通过，共享阶段报告当前为 failed（9/10）。

## 修复行为与跨服务约束

实际云端 helper 补齐 input_files/require_input，按宿主授权清单中的角色或文件名后缀选择唯一文件，重复路径去重，缺失/歧义失败。不扫描其他文件，不解析或转换输入类型。宿主已有文件数量、总字节和传输校验边界保持生效。新增回归直接执行 bundle 的实际字节和真实子进程，而非仅导入本地副本。

测试 cleanup 在一个父会话锁事务中核验本测试账号、会话和原人工租约。运行中导演、用户排队消息、未结束媒体/cleanup、包含归档的 provider 未决，以及尚未退役沙箱都会保留现场并返回 deferred。仅这个测试自己未消费的 queued 媒体回调经 turns.cancel 正常协议写 cancelled、终态事件、引用释放和队列投影，再记录 test.fixture_cleanup 事件及归档。该取消不等于导演成功；业务失败不被改写。不是用户请求的清理入口，也不用于改写那 7 条旧记录。

测试 helper 最多读取 64 个该会话媒体作业、64 个活动轮次，LIMIT 65 越界拒绝；列表使用会话索引，allocation 按有界 job_id 批量查询，provider 使用现有会话状态覆盖索引。最多 64 次调用现有取消事务内逻辑，是独占测试收尾的固定上界，不位于业务热路径。父会话→原任务/队列/引用的锁顺序保持不变；取消、审计事件和启动归档一起提交，故障回滚。最多推进 100 个已有分批删除步骤，只有本测试删除作业 done 后才归档账号；重复或并发收尾不重复取消。

API、导演、媒体状态机、provider、Redis、表结构、入口限额及同类型服务配置均不改变。新任务仍通过原租约/attempt/并发预算分配云沙箱；没有新增外部重试。helper 每次分配按 bundle 内容计算版本并上传，不需要更换云模板或重启服务。十万用户准入与调度路径没有变化；复用本次持续监控期间的两项隔离容量结果，不把本次小规模真实沙箱验收当作十万用户认证。

监控同步将归档未终态作为独立异常输出并去重，退出活跃集合不再等于静默忽略；导演 interrupted 归入失败终态。SQL 查询与索引完全不变，仅在原有界结果上分类和持久去重。六项原观测回归扩展验证这些边界；旧 7 条按已保存快照追查，不改写线上检查点回扫或伪造新业务事件。

## 验证与发布

修复前实际 bundle 三项回归全失败，测试清理四项真实 MySQL 回归全失败；修复后均通过。覆盖任意原始字节、空文件、重复引用、缺失/歧义/未授权输入、原报告脚本调用、明确取消事件、活动/未决/租约变化保留、两个独立连接并发清理。

manifest 新增 3 条 RM-EDIT-KIT、4 条 RM-FIXTURE-CLEANUP 和 1 条独立云端报告验收，总计 214 条（原有 61、新增 153），无 Mock 端到端 41 条，既有 ID/selector 保持不变。新云验收只创建一个独立测试媒体任务，验证实际输入字节数/尺寸、一个完成事件、原沙箱退役和有明确状态的测试收尾，不调用导演模型或生成供应商。它不冒充完整 V3 十阶段复跑。

提交推送后用 scripts/sync_local_deployment.py 同步，核对文件、配置和实际 bundle 版本。无 DDL、配置或前端变更；发布前保留代码/配置/Nginx/观测证据并检查在途任务及 nginx -t。回退代码只影响之后分配的 bundle；已经运行的原沙箱继续按原 execution/attempt 对账，不能重提。

私有调查证据位于 `.data/continuous-observation/archived-queued-root-cause.json`、`archived-stage-failure.json`、`archived-stage-sandbox.log`。隔离回归保留修复前后原始日志。普通非付费 171 个不同 Case 全部通过（先前 61 项与补齐环境后剩余 110 项合并，逐 ID 核对）；两次测试环境缺项中断均保留原报告，未篡改失败结果。159 单元、736 SQL 审查、240 配置及规范检查通过。两项容量证据复用相同准入路径的 observer-capacity-results.json：十万真实 HTTP 到达，3 个任务完成后下一批进入，外部执行器受控；不是十万真实云任务。提交、线上 bundle/云沙箱验收及服务复核见下节。

SQL 审查 JSON 仍为 736 条，本次未改变查询；同时把滞后的 CSV 台账与当前 JSON 同步，避免导出表继续指向旧源码摘要。CSV 中无关运行路径的差异来自已有审查记录同步，不代表业务查询被改写。

## 实际发布验收（2026-12-12 17:04 北京时间）

代码 `d90b0388f06f1cc227f8d912a7a97c7d68985a7c` 已推送 GitHub 并同步线上；436 个跟踪文件逐字节一致，10 份正式配置摘要不变。11 个服务保持原 PID 且全部 active，读取进程实际环境确认同类型实例配置一致。无 DDL、前端变更或服务重启；新任务实际记录的云 runner 版本为 `0a5dee44368e4be39e645ed4a503806278bad644b5af95828f6845a7052e6013`，与线上 bundle 摘要一致且能力探测 verified。

独立真实云验收只提交一次 edit_script，最终 completed/done；报告返回原始文件 1795 字节、96×64，与生成输入完全一致。权威库只有一个媒体完成事件、一个已 retired 的沙箱分配、零生成 provider 请求。测试会话为 deleted、删除作业 done、账号已归档、人工租约释放，留有 test.fixture_cleanup 事件。本次 report 成功路径没有媒体回调；queued 回调明确取消的行为由四项真实 MySQL 回归证明，不能把本次云任务冒充导演接续验收。

原 7 条 archived/queued 记录仍全部保留，原 edit_script 仍为 failed/done，失败结果和原 AttributeError 日志未改写。第一轮增量监控正确报告这次测试的一个媒体完成和一个人工测试轮次终态；没有新增 archived_unfinished、失败或未决资源，四个入口均为 200，索引 ready 且无 revision 落后。私有证据为 edit-kit-real-report.json、edit-kit-postdeploy-verification.json 和 edit-kit-postdeploy-monitor-1.log。发布备份位于 `.data/releases/edit-kit-fixture-20261212-165607/`。

本次证明缺失 helper 的故障路径已修复及测试收尾受保护，不宣称完整 V3 十阶段、所有任意文件算法或十万真实云任务已验证。持续观测继续运行。
