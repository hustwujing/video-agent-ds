# V6 主导演、编剧、视频分析和生成交付真机入口

参考 Case 已进行两次、分镜 Case 已进行三次真实部署验收。分镜前两次均完成真实委派与 plan_init；首次非法 resolution 导致过程 failed，枚举修复部署后未再出现该错误，但第二次引用任务时同时传入手写内容被互斥校验拒绝，修正后完成，原过程仍 failed。工具说明的互斥声明缺口已由 `4787921` 修复并随 `b8f9e45` 部署：任务引用必须同时提供 task/revision，且不能附带 script_shots/script_doc/staging_bible（包括 null/空值）。原两次失败保留；2026-12-16 在 `9c6ab58` 部署后执行的第三次分镜专用 Case 已通过业务及内外两层过程验收，6 个分镜，120.925 秒；无媒体生成。条件 reply 在三次均未触发。参考搜索首次详情 HTTP 412 使原任务失败；局部失败修复部署后，新 Case 的唯一发现任务与原模型请求已完成，但记录 6 次详情 HTTP 412，结果为 ambiguous/partial_result、视频候选 0、预览图片 2、警告 9；导演按原规则创建文字澄清卡，没有用图片冒充视频或继续建计划。缺少原视频选择和分析，业务及过程仍 failed。原诊断 unexpected_or_duplicate_reference_jobs 在此表示预期两项、实际一项，缺少分析任务一项，并非观察到重复提交；原 INFO 不足以进一步判定 WBI 无结果、拒绝还是筛选原因。所有原报告保留，下文的本地结果不能替代真实验收。入口为 `tests/run_real_v6_workflows.py`，审计为 `tests/v6_workflow_acceptance.py`；稳定 ID 已登记到 manifest：

| ID / selector | 参数 | 授权与边界 |
| --- | --- | --- |
| RM-V6-LIVE-STORYBOARD-001 / live_v6_storyboard | `--case storyboard` | 原创多角色方案由真实主导演自主选择工具；要求真实分镜工具与 plan_init、原模型请求和 task/revision/call 绑定。可能产生主导演、分镜模型费用，不授权媒体生成 |
| RM-V6-LIVE-REFERENCE-001 / live_v6_reference | `--case reference` | 实际搜索最多两个视频候选，API 点击准确卡片版本与选项，再由主导演分析该 ref。可能产生主导演、搜索、分析费用，不授权媒体生成 |

分镜初次完成后若持久 task 是 `input-required`，最多回复一次原卡或原会话；不要求模型故意提出问题。已观察原 input-required 与随后同 task、下一 revision 的 completed reply 才标记该覆盖。主导演自行答复导致采样前已完成时，保留实际 reply 操作，但明确 `reply_observed_prior_input_required_not_captured`。无 reply 则 `not_observed`，不冒充澄清通过。case 的委派／建方案主断言与条件 reply 覆盖分别报告；真实产物内容质量和计划是否直接注入原 artifact 不由最终文案推断。

视频参考以 `reference_candidates` 的 discovery_job_id、analysis_job_id、ref_id 和实际选项 token 绑定；研究组要求真实 confirmation_gate_id/revision、selected 状态与准确候选。直接上传分析、不同候选、直接链接确认、重复搜索／分析、额外生图生视频不能替代此链路。

## 编剧与分镜交接

以下三项各用新测试账号、独立会话和私有输出目录，部署后串行，消耗真实导演、编剧或分镜模型额度。禁止提交付费生成。首轮要求两位原创成年角色的短剧本和两句对白。仅接受完整短稿卡，长稿分页由独立用例覆盖。未取得完整内容时停止。

| 参数和清单 ID | 业务和工具检查 |
| --- | --- |
| `writer` / RM-V6-LIVE-WRITER-001 | 原会话中一个 create，编剧发布模式 script，卡片原文摘要与 SQL 一致。没有立项、媒体任务、代确认 |
| `writer_revision` / RM-V6-LIVE-WRITER_REVISION-001 | 原任务下一版 revise，只改第一句。允许移除该句已失效的情绪及潜台词，逐字段核对其他内容 |
| `writer_storyboard` / RM-V6-LIVE-WRITER_STORYBOARD-001 | 原稿 to_video 不发模型请求，核对 18 秒竖屏和原对白。仅确认新稿，确认输入触发分镜与建方案，核对实际 run_state 的原会话、稿件 ID、版本和摘要 |

每稿操作核对输入、MCP 调用、SQL 模型账本和 `script_writer.published`。模型回执必须在同一调用内早于发布。未决、缺失、重复、错误或截断不能通过。只读快照最多 11 条 SELECT，两个角色分别最多四步与四个原请求。编译方案另按账号、会话和当前 run 主键定位一条清单项，退出 SQL 后仅下载该状态文件，按摘要校验，上限 8 MiB 和运行时状态硬上限的较小值。不会拉取整个工作区。专项 SQL 执行计划测试累计 28 条，含独立账号查询。

清单调用子进程时可用 `XIAOBAI_V6_WORKFLOW_LOGS` 传入 JSON 字符串数组，每项格式为 `角色=日志路径`，与下方四个参数相同。若显式传入参数则使用参数。外层 runner 仍逐一传入同序路径。内外层均保留有界原始证据。该变量仅供验收进程使用。

## 原片解析、追问和精查

三个独立入口各自登记新账号与会话。使用同一规格的八秒无声 MP4，内容为左侧红方块在第 4 秒切换成右侧蓝方块。
本地 FFmpeg 只生成这段受控输入，成片不超过 1 MiB。应用目录须有 FFmpeg 和正式 BOSS 直传配置。
身份日志在创建票据、PUT、完成票据前分别记录阶段和已取得的身份。验收上传只访问配置的同源 HTTPS 对象地址，
不携带登录 Cookie，不跟随重定向，签名 URL 不落报告。中断只核对原票据和已发出的请求。

| 参数和清单 ID | 追加检查 |
| --- | --- |
| `analysis` / RM-V6-LIVE-ANALYSIS-001 | 原附件 ID、冻结视频 SHA、原媒体任务、归档事实时间及红左蓝右，转场允许 0.75 秒误差 |
| `analysis_query` / RM-V6-LIVE-ANALYSIS_QUERY-001 | 初次完成后再追问，要求同一原稿摘要、一次模型请求、引用证据和正确颜色顺序。媒体端只能执行一次 video-analysis-query |
| `analysis_refine` / RM-V6-LIVE-ANALYSIS_REFINE-001 | 初次完成后明确授权原片第 2 至 6 秒，校验原片摘要、父版本、新版、绝对时间及转场 |

首次拆镜允许 `reference_analyze` 或 `video_analysis_a2a`，后续操作必须通过后者。每步绑定真实 MCP 派发、
job.enqueued、媒体 CLI 开始及结束和 SQL 冻结模型请求。首次及精查各执行一次准备、一次解析。成功的归档摘要
由原对象复核，结果与原始镜头事实不足时不能凭导演文案判通过。每次快照 7 条有界 SELECT，最多 3 次，
另按唯一任务修订和账号回查每版对象一次，退出事务后传输。隔离库四种查询路径及账号查询共 36 条计划均走索引，
解析步骤用会话索引，关联媒体任务走 `uk_media_id` 唯一等值查找。三项消耗导演和解析模型额度，无 Updream 生成授权。

## 定妆图、拍摄与交付

这四项只允许在完成部署验收、明确整轮剩余额度后串行执行。默认不访问网络、不创建账号。
执行需同时设置 `XIAOBAI_RUN_REAL_V6_WORKFLOWS=1`、`XIAOBAI_RUN_PAID_MATERIAL_SHOOT=1`，
在私有清单中给本次唯一 Case 的 `suite_args` 加入 `--max-credits` 和明确的正整数。
各次调用上限之和不得超过已授权的剩余总额，按原确认单预留金额逐笔核减。未完成对账的金额不释放。
公开清单不写预算、不启用重启。真实导演和其他模型消耗另计，额度只限制原确认单上的 Updream 报价。
每次使用新的私有输出路径，沿用原 ID、执行类和证据策略。内外层四角色日志来源顺序一致。

| Case 参数 | 业务要求 |
| --- | --- |
| `design` | 角色单选、剧本确认、独立批准一张定妆图、按原图审看并选择，停在此处 |
| `design_video` | 上述流程后独立批准唯一 5 秒 paiwo-v7 镜头，核对供应商实际参数及选图字节 |
| `delivery` | 拍摄后另行确认零额度整片合成，核对原 Take、合片记录、输出名、尺寸、时长和完整解码 |
| `recovery` | 拍摄期间独占维护窗口，额外传入 `--allow-service-restart`。执行前核对服务，重启前后核对仍在等待的同一供应商任务、空租约、工作进程替换，最终只能提交一次 |

恢复项在原视频受理并挂起后才允许重启。先按部署清单隔离新流量，防止查询结束后其他用户进入。
出现其他在途任务、服务数量不符、未能持久记录意图时禁止执行。未捕获等待窗口、重启或批准超时、
回执变化、原日志轮转丢失时保留现场并停止扩展。先对账原会话、作业、供应商任务和服务实例。
不得再次重启或另付费重拍来替换证据。结束时核对实际服务、恢复流量并保留私有证据供内容复核。
媒体解码和文件摘要不能证明内容质量。人工审查原片、定妆图及合片后再记录内容结论。

每阶段先核对原账号会话、计划、卡片回执、目标、报价、已有任务和供应商回执。批准意图和累计额度
持久化成功后仅发送一次批准请求。按原 job 追踪申请、派发、每轮 CLI、唯一提交和原任务查询。
视频还要求日志中实际参数摘要与冻结输入相同，下载实际引用图并和已选图逐字节摘要比对。
每个快照 10 条 SELECT，最多 7 次。按会话索引取供应商回执 4、审批 5、报价事件 5、任务关联 5、
卡片响应 6、审图 3、剧本 3 条，均含越界哨兵。另按原审批唯一键每两秒最多查询 120 次，
交付物限定会话和 job 前缀，最多 17 条含哨兵。退出 SQL 后才传输文件，图片 20 MiB、视频 512 MiB。
新增快照、审批和交付查询合计 12 条，连同原 36 条在隔离 MySQL 执行 EXPLAIN 均命中索引。

## 运行与恢复

默认不带 `--execute` 只检查参数、输出前提说明，不连接 API/DB、不创建目录。根负责人在部署成功、核对版本／四类日志和费用范围后执行；各 case 串行，各一个全新私有输出目录：

```bash
PYTHONPATH=.:tests:dsh-worker .venv/bin/python tests/run_real_v6_workflows.py \
  --case storyboard --output .data/real-machine-results/<new-run>/storyboard

XIAOBAI_RUN_REAL_V6_WORKFLOWS=1 PYTHONPATH=.:tests:dsh-worker \
.venv/bin/python tests/run_real_v6_workflows.py --case storyboard \
  --output .data/real-machine-results/<new-run>/storyboard --execute \
  --api http://127.0.0.1:3458 \
  --process-log api=.data/logs/api.log --process-log dsh=.data/logs/dsh-worker.log \
  --process-log media=.data/logs/media-worker.log --process-log gateway=.data/logs/model-gateway.log
```

reference 使用相同命令改 `--case reference` 与新的输出目录。凭证由已核验运行配置加载，不写入命令。运行前原输出目录必须不存在；四类日志必须完整可读，发生在账号注册前。私有 owned-account.json 为本次随机账号恢复凭据，权限 0600；固定测试请求正文在 POST 前 fsync，报告保存请求 ID、正文 SHA 和返回的原 turn ID。Cookie、原模型正文、签名 URL 不进入过程报告。HTTP 仅允许同源，远程必须 HTTPS，不跟随重定向。

没有 POST 自动重试，包括 503；网络异常不改变 request ID，不新建身份重试。脚本进程中断、未知模型／任务、业务失败均保留原目录、会话、账号和任务；成功也保留供复核。**没有自动删除、自动取消或整脚本 resume**。再次换目录执行属于新增有费用验收，不是恢复；原任务只允许按其身份对账。没有改产品／数据库协议、任务调度、预算或生产配置。

## 证据与上限

复用 `V6_HARNESS_ACCEPTANCE.md` 的 `FileLogCapture`、`ProcessCollector`、原行 SHA、双 collector claim 映射；四角色最多 24 文件／合计 4 MiB、16384 观察／单行 128 KiB。外层 runner 必须以相同顺序传全部 `--process-log`，独立读取原字节；内层 claim 把真实 stdout assertion 引用映射到 `process_output`，不信自报 PASS。POLICY 为 agent_required=true、execution/verification、无预期错误豁免。正常业务错误／未知结果阻断，无归属错误保留 needs_review；不按 suite 放行。

最多 128 个真实工具调用／claim 96 KiB；HTTP 响应每次 2 MiB、单请求 socket 超时最多 30 秒、整业务 SIGALRM 默认 1200 秒上限 1800 秒。activity 每 2 秒最多 600 次，只在专属验收会话；没有新在线轮询。最后只读快照和日志落盘在业务截止后有界收尾，SQL 使用现有连接／读取超时，不再提交任务。报告最多 1 MiB，SQL／采集产物各最多 4 MiB。

分镜实际位于 DSH 内部，无媒体任务；本地 gateway 属于沙箱模型链，不是分镜外部端点。四角色均捕获，安静角色保留实际零观察，不伪造媒体／gateway 生命周期；外部模型网关内部日志不在此采集范围。参考流程必须有原媒体 job.start/end。两者都要求 DSH 原 turn.start/end、MCP start/end 与模型／job 的原身份对应。工具白名单仅包含此 case 的专用工具和有限读取，意外沙箱或新路径保留待核查。

## 只读 SQL 审查

owner_id 仅在本次注册后按账号 username 唯一键读取一次。snapshot 先以 conversations 的准确 cid+owner 校验，在 REPEATABLE READ / READ ONLY 事务中读同一原会话；无写入、无行锁、无 JOIN、无循环逐任务查询。完成、失败收尾各自的快照互不拼接成伪一致状态；文件 I/O 与网络均在事务外。

| 表／目的 | 索引范围 | 返回硬界（含溢出哨兵） |
| --- | --- | --- |
| accounts / 本次 owner | username 唯一键 | 1 |
| conversations / owner fence | id 唯一键 | 1 |
| turns | uk_turn_dedupe，cid 前缀，按 dedupe_key 顺序 | 17 |
| media_jobs | uk_media_dedupe，cid 前缀，按 dedupe_key 顺序 | 5 |
| provider_attempts / 禁止额外生成 | ix_provider_conversation，cid 前缀 | 1 |
| storyboard_tasks | idx_storyboard_conversation，cid+is_deleted | 3 |
| storyboard_operations | idx_storyboard_operation_conversation，cid+is_deleted | 5 |
| director_model_requests | 最多 4 个准确 request_id 的唯一键 IN | 5 |
| reference_candidates | uk_reference_candidate，cid 前缀 | 5 |
| research_selection_groups | idx_research_group_page，cid+is_deleted | 3 |
| research_selection_candidates | idx_research_candidate_page，cid+is_deleted | 5 |
| discovery_model_attempts | idx_discovery_delete，cid+is_deleted | 17 |

一次 storyboard snapshot 7 SELECT，reference 8 SELECT，外加一次只读事务配置和 rollback；无逐任务 MySQL 查询。分镜正常最多初次／收尾两次快照，参考仅收尾一次。所有列表拒绝哨兵溢出，不能截断后断言成功。上述分镜和参考两类的 JSON 仅从 job.payload 提取 ref_id，不读取用户正文或完整响应。维护数据、DDL、运行索引与租约不变。

真实隔离 MySQL 测试捕获实际执行 SQL 后逐条 EXPLAIN；计划保存在私有 `.data/source-migration/v6-live-workflows-local/sql-plans.json`。本次只证明专属小规模夹具访问路径与 owner 隔离／17 行越界拒绝，不冒充生产规模或十万用户容量。初版查询按 media_jobs.pk_id 排序被实际 EXPLAIN 发现全索引扫描，已改用准确 cid 前缀索引顺序，原失败日志保留。

## 本地验证结果

`tests/test_v6_workflow_acceptance.py` 最终 **15 项通过**：13 项本地文件／契约测试，2 项随机专属 MySQL 库测试；没有外部模型或生产写入。双 collector 独立重读四日志及真实 assertion 原字节，原 task/revision/model/call 绑定、错身份、未知结果、意外工具、无归属错误、缺角色、准确视频选择和错版本、请求中断后身份落盘与零自动重试均覆盖。默认预检指向不可用 loopback API 仍零请求、零输出目录。真实 SQL 共执行并 EXPLAIN 17 条 SELECT（12 个唯一查询文本），均为 const/ref；两条候选／发现查询最终使用准确 page/delete 索引，无额外 filesort。

最终日志 `.data/source-migration/v6-live-workflows-local-tests-final-indexed.log`；专项源文件 SHA、查询计划 SHA、索引／行数边界及未执行范围在 `.data/source-migration/v6-live-workflows-local/review.json`。`py_compile` 和 `git diff --check` 通过。全局 `scripts/inventory_sql.py` 明确排除 tests/，因此没有新增 FINAL_SQL_REVIEW key；本专项独立保存原执行计划，不伪造公共审批。新增验收脚本并未执行线上自主委派、条件 reply 或真实搜索分析，不能用上述本地夹具给两个云端 Case 计 passed。

## 第三次分镜真机结果（2026-12-16）

原 Case `RM-V6-LIVE-STORYBOARD-001` 在部署 `9c6ab58` 后实际完成，外层 1 passed、0 failed、0 needs_review；内层 observed_errors=0，业务及过程 passed，真实主导演委派分镜师并创建 6 镜方案。本轮未出现旧 resolution 或任务引用／手写内容互斥错误；原两次失败不覆盖。reply_coverage=not_observed，不将主流程通过当作反问分支验收。自有账号和会话按入口约定 retained_for_review_no_automatic_replay，未自动删除，也未授权生图生视频。

原证据私有目录 `.data/real-machine-results/v6-storyboard-contract-2b3b4e73c7fe4f4090c82c2766e82bde`，会话 `f7d94ce8224e420eaf4f897c71a55a70`，原 turn `aecdde8722e24d8fa2f12ab8d58e19d2`。`storyboard/report.json` SHA256 `4398794ebdc46b76979f231e21aa42ddc2b2f05e56ad438e23ae54b4c292b519`；独立 `runner.json` SHA256 `0fd7678e92df5b9dcc7be30edac2b2f89e3d3ba34ffd7c734142a88c3ed5e393`。耗时 120.925 秒；采集四角色原服务日志及真实 stdout assertion，旧日志缺字段不追认为通过。

同一新会话的浏览器只读核验也完成：1360×900、390×844、320×568 均显示 6 张真实分镜卡和“待拍摄”，无横向溢出。一次登录 POST，其余 GET/HEAD，共 30 请求，零 HTTP/页面错误、零业务写入。登录时任务已结束，分镜师工作中及工具结束标签均 not_observed，角色选择/参考卡也未出现；不能扩大为这些交互已验。私有报告 `.data/source-migration/v6-storyboard-browser/contract-readonly-20261216T0030/report.json` SHA256 `735a7ce635622f5c04142a04536a2e0555480a26ecda3b79bcf322bda89f08bd`。

## 2026-12-20 原创定妆实测

首轮 paid-design1 在用户选择原创角色后，首次立项误把名称当角色 ID。后续导演尝试
用镜头编号报价，又把 shot_ids 当成新增定妆图的绑定参数。原方案仅有一张未绑定的图，
验收在批准前拒绝。保留原确认单与测试会话，无生成任务或供应商提交。禁止批准这张旧单。

DSH 明确原创槽位、建图和绑定步骤，报价前按当前 run 的设计图集合校验。原 CLI
对错误的绑定键在写入前拒绝。单图独立创建仍可省略绑定。无新表、缓存、后台池或
外部写入。验收复用原 links 查询，只额外提取受输入上限约束的 shot_ids，仍最多
4 个媒体任务和 1 个溢出哨兵。增加原 extract_qc 作业的准确目标、派发、媒体 CLI
和完成检查，无批准、无生成与重提。原图、视频和合片仍逐笔核对。缺证据不能放行。

先备份配置与程序、核对活动任务和未决提交、检查 Nginx 和数据库兼容性，再联动
更新导演和媒体实例，核对服务、部署文件和入口。回滚恢复同组程序，保留原确认、
用户输入和原请求，不重发。无 API、索引或前端变动。实际付费上限本轮共 10000，
每个调用的单项上限之和不得超过该值。

## 模型估算与原图审看

本次在 experiments/video-agent/overlays/adapter_overrides.json 的
credit_estimates.image_per_task_by_model 为 seedream-5.0-pro 配置单张估算
60 credits。依据为一次独立 2K 文生图期间可用余额减 60、冻结增 60，完成后
冻结归零、余额未返还。查询原任务未返回费用字段，不推定其他模型或规格同价。
旧默认 25 仍供未单配模型使用。旧审批记录及已经保存的 Take 保留原估算。
同版发布或回退 DSH、Media 和适配器，核对真实 dry-run、新审批与实际输入。
无新 SQL、运行队列、用户常驻缓存和网络询价，估价按当前冻结模型查本地映射。
每次真实调用另查余额和冻结。审图须核对实际卡片使用 design: 原图版本，
单张图仍走多选协议。首次误传参数后自行纠正不能计为过程通过。

视频同一配置文件的 credit_estimates.video_per_sec_by_model 目前只为
paiwo-v7 的 720p 配置每秒 60，依据为 5 秒静音图生视频时账户余额下降
300。未实测其他分辨率，不将此次观察外推为官方费率。其他规格沿用原估算。
同版发布或回滚，核对新报价与新 Take 的估算，保留已批准和已执行的原记录。
仅按冻结设置本地读取三个分辨率的覆盖值，无新增外部请求和数据库访问。

## 合片修改与已选附件

788ad5a 的 paid-delivery1 在确认合片前报 Design consent changed。用同一会话原图、
视频和前后两份方案对照，定妆字段全相等，后一次只改后期设置、更新时间和版本号。
附件引用从 BOSS 的含前缀对象变成默认存储的同摘要对象，原确认按规则失效。
隔离库复现同一路径重新发布，修复前原引用断言失败。

小白的导演、Media Worker 共享 ObjectStore.snapshot。恢复已有附件后修改后期方案，
在原清单路径上复用字节核验一致的内容寻址 BOSS 引用，避免重复上传。写入预算预检和
实际发布共用 _publication_ref，发布期再次校验。无新增远程操作、SQL、轮询、并发或
状态表。仍由原父事务复核会话、租约与清单，丢失租约不得发布。原审图、生成授权和
任务身份校验不变。RM-TODOS-DESIGN-REVIEW-020 还验证同路径等长换图恢复待审。
重启前备份并查原任务。回退代码不恢复任何已失效确认。历史 pending 必须重新经用户审图，
原审批不能代替审图。真实修复复验用独立会话，不复用旧批准。

### 编剧交接回归

更新导演指引和 script_writer_a2a 的 brief 参数说明后，检查在途任务并逐台重启 DSH，核对各实例版本与实际配置。无需新配置或表变更。回退时同步还原指引和工具说明。验证实际注册工具、首轮消息、澄清补答及编剧到分镜的真机交接。保留原失败会话，另建独立会话复验。首轮自行修订不能代替用例指定的后续用户修订，不能放宽版本、工具路径和过程证据要求。

### 原任务定位和分镜截断

本轮发布涉及 DSH、由它启动的编剧转分镜协议命令及测试脚本。检查在途轮次及原请求，备份配置，核对兼容迁移和 Nginx，逐台更新 DSH 并检查实际配置。无需新增表或变更限额。回退同步还原工具说明、子任务失败处理及分镜交接说明，保留已写的原失败记录和测试证据。

核对错误里原 task_id、revision 与操作记录一致，finish_reason 和模型请求编号须可区分。分镜截断后不自动补拍、补发或新建任务。按原会话对账后仅以独立测试会话复验。分镜工具测试按选择器独立采集日志，多进程故障测试使用隔离 MySQL、Redis、TCP 代理和本地 HTTP 服务，不计为外部真实生成。

### 诊断和界面证据更新

本批只同步测试、生成清单及说明，核对提交、文件摘要、线上服务与任务，毋须更改服务配置或重启。先重建清单，再按清单分进程执行任务进度、关单、Milvus 故障、下载与预览组，保留每次原始结果。回滚时成组恢复这些测试和清单，禁止重放业务提交。

### 分镜槽位交接

成组同步 DSH 提示、工具说明、分镜协议。滚动更新三个 DSH 实例，发布前后检查在途任务、配置和 Nginx。回滚同组恢复并滚动重启，无数据迁移。分别用全新独立分镜及编剧转分镜会话验收首次立项，错误后修订成功仍保留原错误，禁止重放原任务。

### 界面证据复验

只同步测试、脚本与清单。本批未修改前端资源及业务服务。复验浏览器基础、扩展、素材导出和分域审批，核验原日志摘要与独立断言，保留旧用例编号。回退时恢复整组脚本与清单，不重放原用户操作。

### 沙箱原生工具与模板角色

同步测试脚本和清单，无运行时配置、数据或服务变更。模板手势及双人舞用 char_dafeiyu，双人舞第二角色用 char_doubao，记录实际版本。原生沙箱本地模型验收需验证输入错误、两次正确执行及回执，不能代替外部真实剪辑。整组回退测试文件，不重放供应商请求。

### 导演重启与浏览器流程复验

仅发布验收脚本，不改产品、配置或数据库。两个用例均需新的私有 --output，逐个传 --process-log role=PATH 覆盖 API、DSH、Media 和 Gateway。重启用例需空闲独占窗口及 --allow-service-restart，只重启现有三组 DSH 一次，先后记录 InvocationID，验后检查所有单元。浏览器在删除前核对原轮次状态与刷新后答复。超时或进程退出时保留原始证据，核对原任务，禁止盲重试。回退只恢复上一版验收文件，保留私有回执。

### R146 真机脚本更新

更新测试入口、采集器、清单与验收文档，不涉及服务、前端、数据库或运行参数。保留原始证据，回退时整组恢复对应 Git 版本。使用同一组原始 API、DSH、Media、模型网关日志，以相同顺序给外层和内层传入多次 `--process-log`。V3 阶段矩阵、模板拍摄、上传重拍和付费矩阵接收路径，V4 内层接收 `角色=路径`。沿用独占窗口、全程超时及原付费预算。只有专门的重启用例传入 `--allow-service-restart`。对账前不得补发未知请求。V3 原片分析使用当前 create 白名单，禁用过期 title 字段。

### R147 检索错误发布与恢复

运行时只涉及原 Media Worker 调用的检索 CLI 和宿主诊断。自有 HTTP 夹具分别注入文章和视频验证要求，独立核对主机日志。回归 13 个异常载荷和两次有效空查询，验证隔离 MySQL 的历史错误投影。只读检索按原任务和期限运行，沿用同一租约、取消和终态检查。任务级状态仅在已有诊断上下文持有一项布尔标记，锁内无 I/O。已经在途的并行检索仍按原上限完成，不创建重试、后台作业、额外 SQL 或 Redis 状态。API 和 DSH 读取原公开字段，网关、Indexer、额度、入口及静态资源不变。此前十万到达记录仅为基线。

查空闲、备份配置和代码、检查 Nginx 后同时更新两个 Media Worker。核对进程、健康、配置、原检索工具路径和日志。回退时用同一空闲检查整组恢复上一版本，禁止补发云任务。数据库无迁移。

### 付费拍摄成片匹配

逐镜核对原任务、供应商任务、镜头、版本和已通过技术检查的 video_results。精确匹配同一任务的发布名，逐个验证成片摘要、长度和可播放视频流。任务可能同时产出参考视频，仅按文件前缀、后缀或媒体类型统计不足以证明交付。保留原失败记录。仅同步验收脚本和文档，无迁移或服务重启，回退按同一提交整组恢复。独立新测前先核对原请求终态与清理、预算、入口空闲。

### 真实剪辑控制的原始回执

在测试会话清理前以独占写入方式保存有界只读 SQL 快照，后续过程验收失败也要保留原件。未归属 HTTP 异常保留原状态，不能当作预期异常。恢复测试另核对模型请求、工具序号、交付文本和沙箱回收。本次只更新测试脚本与文档，无服务变更或数据库迁移。按同一提交部署或回退，保留所有原始记录。

### 会话快照的进程缓存边界

可迁移工作区必须在有界遍历和符号链接检查后、计算写集和上传前排除根下的 `home/.cache/` 进程缓存。不得放开研究路径白名单，已有引用按原清单保留，不回写历史任务。发布前核查在途与原始副作用记录，空闲时同组更新三台 DSH 与两个 Media Worker，检查同类配置和健康，复验连续读取、检索和分析。无数据库迁移。回退时整组恢复代码与进程，未决请求先对账。

### V3 公开检索受阻时的分批复验

默认仍为十步。单独核验其他九项时，使用仅包含原九项的清单给每一项传入 `--without-public-discovery`。必须保存执行前计划、全程原始日志、三个不同媒体任务、逐项工具证据和真实清理结果。不得从九项推断公开检索通过，也不得改写其他批次的原判定。按提交同步或恢复测试与说明，无数据库迁移和服务变更。

## 线上复核检索提示

授权真机环境下用 `tests/run_real_v4_workflows.py --case reference_notice` 做独立复核。指定全新的私有
`--output`，同时提供 API、DSH、Media、Gateway 四份原始 `--process-log`，设置
`XIAOBAI_RUN_REAL_V4=1`、`NODE_PATH` 和 `CHROME_PATH`。此项会真实调用导演和检索，禁止提交生成。
V4 图片检索的 `--case discovery --verify-notice` 在发生部分失败时也必须核对页面。

对账原会话、原工具调用、媒体作业及其回调。通过同一登录态在 Chromium 打开线上 Nginx 发布页，
核对相应作业卡上的可见文本与原始用户提示完全一致，能说明限制、结果是否完整以及可执行的下一步。
禁止把外部失败解释为没有素材。记录页面文字摘要、尺寸和只读请求检查。页面无提示、仅有后端日志、
换了会话或失败原因不符都不能算已验证。未触发外部限制时不能算覆盖了这项异常。
保留原始流程验收结果，分别报告用户提示、外部来源可用性和其他未归属错误。
异常中断只对账原始会话，禁止为补证重放请求。

浏览器滚动定位提示后，等待同会话图片与选项预览请求完成，连续一秒无新请求再关闭，最多十秒。
不等待长连接 SSE。媒体 HTTP 错误、超时均阻断验收，不能先删除账号再忽略迟到的请求。

## RM-V6-LIVE-REFERENCE-001 选中公开视频的复核

原关键词、原卡原版本点击首项、两项媒体任务及禁用生成的要求保持不变。视频来源绑定原检索 turn、候选记录、卡片和唯一分析任务的首版 create。验收只读已有归档，不能重新访问外站、换片、上传替代或补调模型。

| 检查阶段 | 证据与异常处理 |
| --- | --- |
| 选片后 | 同一会话同一用户，候选和用户选项一致，原分析记录、冻结文件、归档身份及模型槽位一一对应。仅有检索回执、等待补素材、任务失败、迟到回执、重复分析、换版或取消均不放行 |
| 归档读取 | 退出只读事务后串行读取候选、实际视觉文件、结果和详细归档，每份一次。只允许默认桶完整摘要和长度。原视频流与同一 BV 的关键帧拼图分开记录，拼图不证明完整视频或精确时间。候选已知分集 CID 时必须一致，搜索记录没有 CID 时仅能交叉核对 BV、页、准备文件中的正 CID 和被冻结的字节，不能独立证明外站返回了哪个分集 |
| 交付与复核 | 核实视觉可解码、原模型完成、镜头事实及结果各为 1 至 4 镜、预览逐镜一致，终检快照仍匹配下载前证据。缺失、中断、超时、失租、原件不同或版本漂移保留现场，不重放。过程须含原始工具派发及媒体端命令路径。外站拒绝不能记作通过 |

仅更新验收脚本及说明，按同一版本同步和恢复，无 DDL、服务或入口限额变化。每次验收独占会话，最多两次只读快照，各用一个连接，无写锁。沿用会话媒体唯一索引和模型删除索引，增加首次分派、任务及操作三条查询，分别按 idx_reference_dispatch_page、idx_video_analysis_conversation、idx_video_analysis_operation_conversation 的会话、软删除和 id 前缀最多取两行，第二行即拒绝。模型最多取 17 行，媒体最多取 5 行，超限拒绝。归档受整次截止和逐次传输时限约束，报告只含身份、摘要及有界字段，不含来源地址、原响应、视觉正文或凭证。离线夹具不等于真实 SQL 或在线通过。完工复审后须验证隔离库 WorkflowReceiptSQL 的 EXPLAIN，再按原授权和上游可用情况独立验原用例。
