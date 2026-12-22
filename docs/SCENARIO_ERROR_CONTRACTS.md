# 用户场景错误审计

与 [API 契约](API_RECEIPTS.md) 和 [内部契约](ERROR_CONTRACTS.md) 按操作和事件交叉核对。表中测试为 tests/ 下的入口，待审表示尚未验证完整链路，部分表示仅下文列出的分支有浏览器证据。登记、单测通过均不能代替场景通过。

| 编号 | 操作 | 故障注入 → 预期用户结果 | 测试入口 | 状态 |
|---|---|---|---|---|
| S01 | 登录与恢复 | 过期、撤销、越权 → 区分重新登录与无权限，不泄露他人资源 | check_auth_notice_client.cjs | 部分 |
| S02 | 发送与追加 | 限流、追加超时 → 保留草稿与原请求身份，已受理不重复投递 | check_submission_errors.cjs | 部分 |
| S03 | 导演执行 | 模型断流、工具拒绝、进程退出 → 指明阶段及原请求是否待核对 | check_director_failure_evidence.py | 部分 |
| S04 | 编剧与分镜 | 缺 artifact、身份错配、内容拒绝 → 显示模型回执原因，不归因用户输入 | test_child_error_contract.py | 部分 |
| S05 | 上传 | 任意类型、空文件、容量或存储拒绝 → 标明失败文件与阶段，未知不重传 | check_attachment_upload.cjs | 部分 |
| S06 | 素材馆 | 上传失联、索引异常、搜索坏页、引用失效、删除竞争 → 保留编号，区分无结果 | check_cross_layer_failures.cjs | 部分 |
| S07 | 外部搜索 | B 站或图片来源部分失败 → 区分部分、全失败、零命中 | check_source_research.py | 部分 |
| S08 | 视频解析 | 原片不可用、分析失败、归档缺失 → 区分需补素材与模型异常 | check_video_analysis_worker.py | 部分 |
| S09 | 图片生成 | 并发部分失败、依赖阻断 → 保留成功图，指出阻断项 | check_image_dependencies.py | 部分 |
| S10 | 视频生成 | 限流响应、额度不足、未知、受理后拒绝 → 展示具体原因与核对建议 | check_cross_layer_failures.cjs | 部分 |
| S11 | 音频生成 | 配音、音乐、音效拒绝或超时 → 区分资源和受理状态 | check_cross_layer_failures.cjs | 部分 |
| S12 | 沙箱剪辑 | 创建、执行、产物发布、清理失败 → 同时展示主因与不同的附加异常 | check_cross_layer_failures.cjs | 部分 |
| S13 | 确认与交互 | 确认后导演失败、拒绝、重复确认、规格错误 → 原卡对应原轮次 | check_cross_layer_failures.cjs | 部分 |
| S14 | 预览与下载 | 失效、损坏、下载中断 → 区分资源与生成失败，保留产物 | check_chat_file_previews.cjs | 部分 |
| S15 | 取消与恢复 | 取消竞争、租约过期、重启、迟到事件 → 终态准确，附带异常仍可见 | check_cross_layer_failures.cjs | 部分 |

## 证据与剩余边界

- S06 验证上传未确认、搜索失败和迟到响应。S09 与 S10 对比图片明确限流和视频受理未知，并核对视频已受理后内容拒绝。使用隔离处理器及事件，未调用付费服务。
- S12、S15 在事件入口注入执行失败并伴随发布失败、取消带双错、相同错误去重。S13 注入确认后导演失败，回放带 consumed 状态的确认记录。核对卡片原因、建议、各自编号、取消状态、私有字段不显示、无新增写请求。尚未覆盖真实 SSE 断连、跨页或重新登录。
- 每条分支记录正常对照、故障点、原请求身份、受理与重试事实、持久化结果、事件、实时 DOM、刷新及重新登录后的 DOM。检查无重复付费、无敏感回显、迟到事件不覆盖新状态。隔离注入标明替代层。真机还需过程日志和实际工具路径。
- 新增业务同步更新四份清单，含[恢复矩阵](ERROR_RECOVERY_CONTRACTS.md)。全部分支具备上述证据后才能标为通过。运行 python -m unittest test_scenario_error_contracts 检查登记，浏览器用回环静态站运行 node tests/check_cross_layer_failures.cjs。

## S01 至 S05 的隔离证据

- S01 使用 check_auth_reasons.py 的独立数据库和 Redis、check_auth_notice_client.cjs 的五种会话故障，以及 check_attachment_upload.cjs 普通上传无正文 401。登录页保留过期原因与编号。仍需跨账号重新登录对照。
- S02 使用 check_live_client.cjs 对比 422 明确未受理与 202 回执损坏，后者保留原草稿和编号，刷新不重发。check_waiting_client.cjs 覆盖等待取消。追加到原生会话的断线竞争另验。
- S03、S04 使用 check_cross_layer_failures.cjs。真实导演结束原因校验和编剧、分镜模型空正文分类后，将错误注入 turns.finish，隔离数据库和模型，核对事件消费与历史中的系统消息。未验证子任务到导演决策的中间环节、真实进程退出或缺 artifact 的全流程。
- S05 使用 check_attachment_upload.cjs 验证未知扩展名的坏票据、签名 PUT 拒绝、原票据条件重试和普通上传失联。另用 check_credit_views.py 的 AttachmentBoundary 验证登录后原始上传在读取正文前被拒绝，核对 409 attachment_direct_required、原请求日志、未登记附件与零对象访问。真实容量边界及存储故障另验。

## S06 至 S10 的隔离证据

S09、S10、S15 在意图落库后、HTTP 首字节发出前到达截止或丢失租约，要求停止发送、原单恢复、未交付到期解冻。见[独立隔离用例](../tests/check_direct_send_fence.py)。该组通过受控视频路线检查传输与账本，未验证真实供应商及浏览器。同步图片发出后继续接收回执见[离线传输用例](../tests/test_direct_send_fence.py)。

- S06 在 check_cross_layer_failures.cjs 注入同一节点同时发生元信息与完整包故障，检查两条原因和 HTML 转义。索引积压、删除与引用竞争仍需跨服务复验。
- S07 在 check_v6_reference_message_client.cjs 验证检索不完整、真实空结果、缺失公开提示、编号、取消和失败的区别，检查历史和手机宽度。未请求真实搜索服务。
- S08 使用 check_video_analysis_worker.py 核对无原片、取消、迟到准备结果、原件变化和归档恢复，浏览器核对需补素材与失败的区别。模型和媒体来源隔离，未验证真实供应商链路。
- S09、S10 使用 check_image_dependencies.py、check_provider_outcomes.py 检查兄弟节点、依赖失败、原请求和拒绝。check_cross_layer_failures.cjs 注入部分图像或视频已完成的失败事件，检查原错误、匹配的下载入口、无匹配时不声称有产物、刷新不重提。下载字节由 run_v6_browser_contracts.py delivery_links 使用独立文件验证。真实付费、重新登录和端到端事件关联仍待验证。

## S11 至 S15 的隔离证据

- S11 使用 check_cross_layer_failures.cjs 将音频和音乐公开审核失败样例经事件发布与页面刷新，检查公开原因、建议、编号。未配置对应直连供应商，未验证真实受理、查单、重放或超时。check_v6_audio_client.cjs 使用本地 WAV 试听和解码错误注入，手动恢复不自动播放。未实际合成付费音频。
- S12 使用 test_sandbox_failure_semantics.py 验证执行失败、发布竞争、旧修订和重复提交保护。浏览器双重错误从事件入口注入，尚未串联真实云沙箱清理到 UI。
- S13 使用 check_v4_interactions_client.cjs 验证选择卡超时保留请求、用户手动恢复使用相同身份、旧事件不能覆盖新修订。未模拟跨设备恢复。
- S14 使用 run_v6_browser_contracts.py 的 chat_file_previews、library_preview_scope、delivery_links 检查真实本地文件、下载字节和预览归属。check_cross_layer_failures.cjs 验证生成视频网络错误、重绘和元数据恢复。浏览器媒体事件不能证明具体 HTTP 拒绝原因。尚未覆盖真实对象存储中途断流。
- S15 使用 check_cancel_result_contract.py、check_generation_cancellation.py 验证并发取消、已完成、过期租约和接管。check_cross_layer_failures.cjs 在适配器注入切换对话后的迟到错误，区分停止回复与取消任务。仍需覆盖真实断连重启和跨页恢复。

## 第二轮 · S02、S03、S13、S15 的恢复与回放

- check_live_client.cjs 通过 Chromium EventSource 接收 503、正常轮换、空 payload 的错误事件和紧随其后的终态。坏流关闭，旧流后续消息不推进游标。测试推进等待期限后按原位置重连，恢复后正常结束。check_activity_wait_client.cjs 核对刷新竞争及依赖错误。
- check_pagination_client.cjs 在同一旧页重建已消费审批、接续与失败，读取旧页的审批卡和编号，不改变实时游标。回最新页不显示旧卡。模拟落后于实时事件的尾页迟到，已显示的中断及编号必须保留。审批和终态分属不同页且缺上下文时仍需单独验证。
- test_history_crash_replay.py 在隔离 MySQL、Redis 下让两个独立写入进程分别在提交前后直接退出。对比事务状态、游标、事件唯一性、原轮次与排查编号。使用真实 db.event 和 history.window，直接注入中断事实，不证明生产 Worker 崩溃后的租约接管。
- test_generation_recovery、test_sandbox_recovery、test_media_restart_proof 分别检查原产物、沙箱准备和重启证据。进程身份模拟与上述真实写入进程测试分别记账，不触发付费重发。

多卡逆序回复与重复末卡由 check_v4_interactions 覆盖 SQL 投影、活动历史和唯一接续。check_director_inbox_flow 在原生会话未结束时提交第二卡操作并核对独立工具输入。check_v4_interactions_client.cjs 覆盖刷新后逐卡草稿与重复事件，独立验证旧请求核对失败时保留原身份。

## 直连审批与排队

[隔离准入用例](../tests/check_direct_admission.py)覆盖跨用户、重复确认、过期报价、改价、余额不足、队列满、提交失联和未启动取消。拒绝路径须验证无冻结、无新增任务及接续副作用。已受理重放查原任务。queue_wait_timeout 只在排队清理和整批释放一起提交后生效。

## 直连批次

S09、S10 的图片或视频校验反复失败时，保留原结果链、原积分冻结和独立项。修复后仅从原件交付，逾期未交付则解冻，用户不必重新发单。见[回收恢复检查](../deploy/providers/direct-dispatch.md#重复校验退避)。

[无库回执单测](../tests/test_direct_collection_diagnostics.py)复核明确失败或原图未交付与兄弟项超时同时出现时，用户看到解冻和禁止整批重提的提示，内部可定位原始错误。迟到终态已明确时不再使用过期超时作主因。

tests/check_cancel_inflight.py 独立检查提交未确认、已受理查单异常期满后原编号及公开状态。tests/check_direct_dispatch.py 覆盖提交前取消、已受理无法取消、拒绝诊断隔离、局部失败、上游未知及到期。以实际余额、资产数和公开事件核对，禁止由终态字符串推算积分。证据为隔离 MySQL 和模拟协议，未验收真实浏览器下单。

[单图编辑](../deploy/providers/direct-reference.md)需覆盖审批后附件失效、读后发送前删除、错误版本仍返回 200、存储超时和提交后删除。检查积分流水、发单次数、公开错误及私有接续。混合批次只计已交付项。

## 报价、消费与查账

复测单图、单参考图、视频、素材缺失、超时、授权过期、变更与重复投递，逐条核对原单、资产、冻结、实际核销和解冻。账号切换、并发退款和迟到读取只显示同一主体一致快照。见[查询矩阵](../deploy/providers/credit-views.md)。

## 直连生成的方案写回

混合交付时只展示已核销目标附件。方案写回失败须同时保留原失败原因和 plan_update=unavailable 的附件提示。验收时核对原订单一次核销和未交付项解冻。

### 视频审核后再次确认

同项目同镜头同模型未修改输入再次确认，先按原单查受理。新授权若命中原审核拒绝，不建立请求，按原冻结解冻。用户看到此前未过审及修改提示，Agent 记录 direct_input_policy。仍在执行的原任务查询不受影响。

S12、S15 的运行对象归档结果未知时，用户看到原任务编号、失败阶段和避免重复执行的建议，内部保留原写入及核对故障。使用[工作区专项](../deploy/BOSS_WORKSPACE.md)独立验证真实写入和回读，不据此声称已覆盖前端或完整任务链。

## 检索和参考分析的过期回执

S07、S08、S15 已结束的任务不因占位释放后的模型回执变成已交付，后续仍按原任务核查。见[过期与重复回执验证](../deploy/V6_SQL_REVIEW.md#发现模型的任务锁与回执)，仅覆盖账本边界。
