# HTTP 回执契约清单

按服务与路由登记。消费位置为 frontend 下的脚本和检索锚点，横线表示无直接浏览器请求。状态列是路由声明的成功状态，文件流另允许范围读取 206 和服务端签名跳转。静态页面由 Nginx 发布，不计入 FastAPI 业务路由。

所有写请求遇到非成功状态必须先处理错误，不能执行成功分支。未确认不自动重放。明确的准入等待按原身份退避。读取失败保留既有状态，二进制和 SSE 由对应浏览器组件消费。下表描述验收要求，路由检查只核对清单与消费位置，行为需另跑故障注入和浏览器测试。

| 服务 | 方法 | 路径 | 状态 | 消费位置 | 关键条件 |
|---|---|---|---|---|---|
| api | GET | `/api/conversations/{cid}/interactions` | 200 | - | 交互卡片分页返回 items 和游标，工作台从历史及事件恢复卡片 |
| api | POST | `/api/conversations/{cid}/interactions/{gate_id}/responses` | 202 | backend.respondInteraction | 核对卡片 ID、轮次、动作对应状态和版本，刷新版本加一 |
| api | GET | `/api/conversations/{cid}/interactions/{gate_id}/script-pages/{index}` | 200 | interactions.script-pages | 页码、总页数、行数组及首页目录，失败保留编辑内容 |
| api | GET,HEAD | `/api/conversations/{cid}/interactions/{gate_id}/media/{option_id}/{index}` | 200 | interactions.media | 选项的媒体流，按卡片版本加载 |
| api | GET | `/api/conversations/{cid}/media-models/{operation}` | 200 | - | 会话鉴权后查询图片或视频模型，规格校验、推荐和估算仅预览，无提交授权。见[选模方案](../deploy/MEDIA_SELECTION.md) |
| api | GET | `/api/agent-settings/policies/{role}` | 200 | - | 全局策略及权限，编辑器通过会话设置读取策略摘要 |
| api | GET | `/api/agent-settings/policies/{role}/prompt` | 200 | agent-settings.policies | 角色、策略版本和原文，过期版本禁止覆盖 |
| api | PUT | `/api/agent-settings/policies/{role}` | 200 | agent-settings.write | 策略角色及预期版本加一 |
| api | GET | `/api/conversations/{cid}/agent-settings/{role}` | 200 | agent-settings.load | 角色、所有者、个人与全局版本、模型范围、分页边界。直连时 policy.allowed_models 取可售交集，policy.providers 标明各模型供应商。仅管理员可见 policy.managed_models 供全局编辑 |
| api | GET | `/api/agent-settings/builtins/{role}/{name}` | 200 | agent-settings.builtins | 角色、内置名、摘要、文本匹配 |
| api | PUT | `/api/conversations/{cid}/agent-settings/{role}` | 200 | agent-settings.settle | 角色及 selection_revision 为预期值加一 |
| api | GET | `/api/agent-settings/profiles` | 200 | agent-settings.paginate | 个人版本列表及游标 |
| api | POST | `/api/agent-settings/profiles` | 200 | agent-settings.settle | 偏好 ID、角色与下一版本 |
| api | GET | `/api/agent-settings/profiles/{profile_id}/versions/{version}` | 200 | agent-settings.versions | 偏好 ID、版本与正文 |
| api | POST | `/api/agent-settings/profiles/{profile_id}/archive` | 200 | agent-settings.archive | 目标 ID、版本及 archived 为真 |
| api | GET | `/api/agent-settings/receipts/{request_id}` | 200 | agent-settings.receipts | 按原请求查询并复用对应写回执校验 |
| api | GET | `/healthz` | 200 | backend.probeHealth | status 为 ok，预热返回 503 |
| api | GET | `/api/limits` | 200 | backend.limits | browser 参数，素材页采用有界分页默认值 |
| api | GET | `/api/admission` | 200 | waiting.available | 只有 available 为真才刷新，离线退避 |
| api | POST | `/api/register` | 201 | login.register | 注册用户名等于提交去空白后的用户名 |
| api | POST | `/api/login` | 200 | login.login | 登录用户名与提交值一致 |
| api | POST | `/api/logout` | 200 | studio.logout | ok 为真才离开工作台 |
| api | GET | `/api/credits/balance` | 200 | credits.balance | 登录账号标识、账户版本、开户标记、可用和冻结四位精确积分。失败不置零 |
| api | GET | `/api/credits/transactions` | 200 | credits.transactions | 同一账号、游标与页界、入账顺序及余额变化，校验通过再替换当前页 |
| api | GET | `/api/credits/orders/{order_key}` | 200 | credits.order | 原订单号、账号、账户版本、明细与合计、实际解冻和责任归属。过期响应不得覆盖已核实视图 |
| api | GET | `/api/conversations` | 200 | backend.listConversations | 分页 items 或列表，逐项检查对话 ID。工作台连接提示以该读取结果为准，列表刷新失败保留已有会话 |
| api | GET | `/api/conversations/{cid}` | 200 | studio.requested | 深链返回相同对话 ID |
| api | POST | `/api/conversations` | 201 | backend.createConversation | 新 ID、标题，复制不能返回源 ID，未知保留原请求 |
| api | POST | `/api/conversations/{cid}/messages` | 202 | backend.sendPrompt | 轮次 ID，明确未受理才按原身份重试 |
| api | GET | `/api/conversations/{cid}/activity` | 200 | studio.deferLiveRefresh | 运行及排队布尔值和游标，202 refreshing 使用有限退避 |
| api | GET | `/api/conversations/{cid}/history` | 200 | studio.syncLiveHistory | events 数组，按游标接续 |
| api | GET | `/api/conversations/{cid}/events` | 200 | studio.EventSource | 事件流，按序列恢复并区分刷新竞争和真实失败 |
| api | POST | `/api/conversations/{cid}/approvals/{approval_id}/{decision}` | 200 | backend.respondUi | 返回提交的 approved 或 declined，已消费后重放批准返回原决定，不重复排队。直连报价过期或方案变化返回 409 |
| api | POST | `/api/conversations/{cid}/assets` | 201 | backend.uploadFile | 仅隔离测试的原始文件上传。线上拒绝并返回 409 attachment_direct_required，禁止自动重发 |
| api | POST | `/api/conversations/{cid}/assets/prepare` | 201 | backend.uploadFile | 当前对话附件 ID、签名分片清单、固定片长及过期时间 |
| api | POST | `/api/conversations/{cid}/assets/status` | 200 | backend.uploadAttachmentParts | 原 ID 和已接收的分片编号 |
| api | POST | `/api/conversations/{cid}/assets/commit` | 201 | backend.uploadFile | 核对相同 ID 及文件名，同一附件只登记一次 |
| api | POST | `/api/conversations/{cid}/assets/abort` | 200 | backend.cancelAttachment | 原 ID 与 cancelled 为真 |
| api | POST | `/api/conversations/{cid}/assets/import` | 201 | backend.transferFile | 资产 ID 及文件名，未知先查文件列表 |
| api | POST | `/api/conversations/{cid}/assets/{asset_id}/export` | 200 | backend.transferFile | 附件传输字节数与源文件大小相同 |
| api | POST | `/api/conversations/{cid}/workspace-export` | 200 | backend.transferFile | 工作区传输字节数与源文件大小相同 |
| api | GET,HEAD | `/api/conversations/{cid}/assets/{asset_id}` | 200 | backend.attachmentView | 线上经鉴权后实际返回 307，预览和下载保留原资产链接 |
| api | POST | `/api/library/exports` | 202 | library-exports.sendPending | 任务 ID、范围和已知状态，待确认保留原请求 |
| api | GET | `/api/library/exports` | 200 | library-exports.refresh | 所有者一致，任务列表 ID 唯一，状态已知 |
| api | GET | `/api/library/exports/{key}` | 200 | library-exports.download_url | 同一任务完成且无下载错误才跳转 |
| api | POST | `/api/library/exports/{key}/cancel` | 200 | library-exports.cancel | 同一任务已进入终态或运行中且明确请求取消 |
| api | GET,HEAD | `/api/library/exports/{key}/download` | 200 | library-exports.download_url | 同源私有下载，过期先查原任务 |
| api | GET | `/api/library/items` | 200 | library.load | 分页素材列表、版本和分类计数 |
| api | GET | `/api/library/items/{ident}` | 200 | library.detail | 同一素材 ID、标签及文件数组 |
| api | GET | `/api/library/items/{ident}/sync` | 200 | library.detailPage | 节点数组和分页 |
| api | GET | `/api/library/items/{ident}/files` | 200 | library.detailPage | 文件列表 |
| api | GET | `/api/library/items/{ident}/history` | 200 | library.detailPage | 上传历史列表 |
| api | POST | `/api/library/uploads` | 201 | library.upload | 素材 ID、上传 ID、正版本，未知核对记录 |
| api | GET | `/api/library/uploads` | 200 | library.upload-records | 上传记录列表，逐项展示失败原因 |
| api | GET,HEAD | `/api/library/items/{ident}/download` | 200 | library.download | 素材包文件流 |
| api | GET | `/api/library/examples` | 200 | - | 示例元数据列表，浏览器直接使用分类下载入口 |
| api | GET,HEAD | `/api/library/examples/{kind}/download` | 200 | library.exampleLinks | 示例文件流 |
| api | GET,HEAD | `/api/library/items/{ident}/preview` | 200 | library.preview_url | 图片预览流 |
| api | DELETE | `/api/library/items/{ident}` | 200 | library.deleted | 软删除标记与正版本号 |
| api | GET | `/api/library/sync-status` | 200 | library.sync-status | 节点数组及分页 |
| api | GET | `/api/studio/catalog` | 200 | backend.listCatalog | results 数组及游标 |
| api | GET | `/api/studio/presets` | 200 | backend.listPresets | 分页 items 或列表 |
| api | GET | `/api/conversations/{cid}/runs` | 200 | backend.listRuns | 运行列表及游标，过期页面丢弃 |
| api | GET | `/api/conversations/{cid}/runs/{rid}/view` | 200 | backend.getRunView | run_id 匹配路径，失效读取丢弃 |
| api | GET,HEAD | `/api/studio/library` | 200 | studio.mediaUrl | 素材媒体流 |
| api | GET,HEAD | `/api/conversations/{cid}/workspace-media` | 200 | studio.mediaUrl | 工作区媒体流 |
| api | GET | `/api/conversations/{cid}/files` | 200 | backend.listFiles | 资产与工作区数组、标识和非负整数大小 |
| api | POST | `/api/conversations/{cid}/studio-actions` | 202 | backend.action | 轮次 ID，查询不能替代提交 |
| api | GET | `/api/conversations/{cid}/turns/{tid}` | 200 | backend.action | 已定义轮次状态，保留失败信息 |
| api | POST | `/api/conversations/{cid}/turns/{tid}/cancel` | 200 | backend.stopReply | 取消中或真实终态 |
| api | POST | `/api/conversations/{cid}/jobs/{jid}/cancel` | 200 | backend.cancelJob | 取消中或实际媒体终态 |
| api | GET | `/api/conversations/{cid}/jobs/{jid}` | 200 | - | 媒体主状态、取消标志及结果。生成任务另含 progress.stage、可选 item_id、stage_started_at 毫秒时间戳和可信 percent。仅 provider_waiting 阶段的 cancel_notice=true 明确表示供应商无法取消。工作台从历史和事件恢复 |
| api | DELETE | `/api/conversations/{cid}` | 200 | backend.deleteConversation | 同一对话 ID 及 deleting 才清草稿 |
| gateway | GET | `/healthz` | 200 | - | 网关健康状态 |
| gateway | POST | `/v1/models/{harness}/v1/{route:path}` | 200 | - | 内部模型调用，按实际上游状态、流结束和用量对账 |

素材馆 /api/library/items 与 /api/studio/catalog 对异常检索回执返回 HTTP 503、Retry-After 5 和 material_search_receipt_invalid。展示具体原因，禁止将失败页转为空列表。正常零命中仍返回 200。

素材馆列表在渲染前核验版本、分类计数、素材 ID、标签和续页游标。旧查询的成功、失败及等待后的重试均受当前查询序号保护。上传失败若收到合法 X-Upload-Id，显示上传记录编号和排查编号，先按记录核对，不提供未受理批次续传。见 [跨层复审](ERROR_CONTRACTS.md)。

业务场景按[用户场景错误审计](SCENARIO_ERROR_CONTRACTS.md)核对，接口或内部单点通过不代表整条链路通过。

S01、S02、S05 的浏览器回归覆盖空正文 401 的认证响应头、消息未受理与坏回执的区别、原始上传回执未知时的按钮状态。详见[场景证据](SCENARIO_ERROR_CONTRACTS.md)。

S06 至 S10 的读取与回放检查见[场景清单](SCENARIO_ERROR_CONTRACTS.md)。素材详情分别消费 error、package_error，任务回放独立判断终态、检索完整性和已交付产物。

选择提交超时与停止、取消迟到回执的消费规则见[场景 S13 和 S15](SCENARIO_ERROR_CONTRACTS.md)。播放器独立于任务回执，不因播放异常再次生成。

### 历史窗口与实时事件

历史 events 逐项检查正整数 seq、非空 kind 和对象 payload，检查可选 context、state 和 cursor。活动快照与 SSE activity 共用状态校验。check_api_receipts.cjs 包含 80 次异常注入。断流、跨页与进程退出的证据和边界见[场景清单](SCENARIO_ERROR_CONTRACTS.md)。

独立问题沿用原交互接口，历史和快照可同时包含最多四张活动卡。question_group 与 member_ids 由服务端生成。每张卡独立使用原 id、revision、request_id 校验回复。刷新只改变本卡版本，过期历史不可替代活动快照或提交授权。

编剧确认卡的 custom 回复可显式携带布尔 refresh_prompt。为真时，除原有身份校验，还必须收到 response.action 为 custom 且 response.refresh_prompt 为 true。缺失时保留原请求号及内容待核对，禁止生成新号重发。普通改稿不传此项。

## 图片和视频生成

run_generation 的 job.completed、job.failed、job.cancelled、媒体 turn.queued 及单项任务查询使用同一公开结果。进度按原条目统计，仅展示固定原因。错误只保留 code、message、phase、guidance、retryable、side_effect_state、reference。API 读取历史记录时也过滤私有明细。design_results、video_results 各至多 100 项，保留原标识、状态和站内产物路径以匹配已交付附件。其他任务协议不变。验证见[接口测试](../tests/test_generation_error_views.py)及[进程退出重放](../tests/test_history_crash_replay.py)。

## 直连媒体接续

复用任务查询、资产读取、进度和终态事件，无新路由。按 design_results 或 video_results 返回有界的目标及状态。部分失败保留成功资产，未交付项的解冻提示来自已提交凭证。到期仍未确认结果时，error 保留仍适用的原 reference、phase 与 side_effect_state，区分已受理与受理未知。混合解冻时优先展示受理未知，其次是已受理未决，retryable 为 false，提示勿重提整批。该状态仅描述其中一项。私有诊断只附到受权内部接续，公开历史及 SSE 须过滤。见[直连任务](../deploy/providers/direct-dispatch.md)。

[重复校验退避](../deploy/providers/direct-dispatch.md#重复校验退避)期间按原任务查询，仍为已生成待交付。无新状态或重提入口，内部调度参数、私有诊断及冻结时钟均不随 HTTP 或 SSE 返回。

直连生成的首次 POST 被本地时限拦截时仍查原任务。已准备提交、等待响应等阶段均不能证明上游受理。接管后按原请求事实显示未确认，解冻只看原订单交易。内部 `direct_send_fenced` 和时限不进入 HTTP 响应或 SSE。

[直连编辑](../deploy/providers/direct-reference.md)复用 processing_inputs 表示正在核验原件，此时未确认供应商受理。direct_input_unavailable 仅在核实对应目标未发且已解冻后返回。公开结果不携带原件标识、对象地址或内部诊断。

## 直连视频参考

直连报价 items 中，图片编辑使用 reference_asset_id。视频参考使用有序 references，首项 kind 为 image 或 video，可选次项为 audio。双视觉参考则严格依次为 image、video。每项只含 kind 和本会话 asset_id。展示用途并明确不承诺保留原声。无参考的规格不返回引用。确认接口与幂等身份不变。

[手势控舞模板](../deploy/providers/template-reference.md)使用 template_to_video。报价项另携带 template_id、original_audio_sent=true、preserve_original=false 和 enable_audio=false，前端应明确提示输入原片含音轨外发、输出静音，不能用输出静音推断原音未发送。original_audio_sent 表示批准后将发送的内容，不能据此判定已提交或已受理。选模预估另提示 original_audio_consent_required=true，不产生传输授权。

## 会话附件的 BOSS 直传与恢复

线上 `GET /api/limits` 返回 `direct_upload=true` 和 `boss_origin=https://boss-shjd.biliapi.net`。以下 POST 均在 `/api/conversations/{cid}/assets/` 下，携带同源登录凭据。按原会话、用户及上传编号授权，服务端控制准入，不得在事务内等待 BOSS。

| 动作 | 受理与恢复 |
| --- | --- |
| prepare | 提交 `{name,size}`。201 返回 `{id,part_size,expires_at,parts}`。ID 为 32 位小写十六进制，过期时间为 Unix 秒，片长为 8388608 字节。分片按 1 起编号，逐项核验 `{url,headers,part_number,size}`。空文件由服务端处理，返回空清单 |
| 分片 PUT | 按序将原 Blob 切片发往指定 BOSS HTTPS 源。拒绝重定向，不带 Cookie、来源页或平台凭据。仅 200 确认当前分片，不能据此视为附件已登记 |
| status | 用户手动继续时提交 `{id}`。200 返回 `{id,received}`。核验相同 ID、唯一编号、整数范围及片数。只发送未收到的片，禁止因断线重建上传或自动切换通路 |
| commit | 提交 `{id}`。服务端核验原对象，复核对话归属和删除状态，原子登记附件与事件。仅 201、相同 ID 和带 ID 前缀的有效文件名可暂存。丢失回执先对账，按原编号恢复，禁止重复登记 |
| abort | 提交 `{id}`，仅 200、相同 ID 和 `cancelled=true` 表示取消确认。中断本地连接无法证明远端撤销，迟到结果不得加入新草稿 |

上表接口清单的 HTTP 状态列对应路由声明。在线文件 GET 和 HEAD 通过同源 API 登录与授权后，实际返回 307 到对应方法的 BOSS 短时签名地址。过期后从原入口重新鉴权。浏览器只持久化稳定业务身份。日志和诊断排除原文、签名、URL 查询参数及凭据。详见[部署与恢复](../deploy/ATTACHMENT_UPLOAD.md)。

脚本发起的下载前 HEAD 只在同源检查平台拒绝，不跟随 307，不把重定向当作字节到达证明。浏览器再从同源入口原生 GET。文本预览由脚本限量跟随 GET，BOSS 错误不进入平台登录或错误解析。素材导出详情必须返回原任务同源下载入口。详见[浏览器取件与异常恢复](../deploy/ATTACHMENT_UPLOAD.md#浏览器取件与异常恢复)。

检索、参考分析与审片的任务查询和事件继续以原媒体任务状态为准。原请求过期后追加的模型响应只供内部核对，不新增 HTTP 字段、事件或成功交付。见[回执竞争](ERROR_RECOVERY_CONTRACTS.md#检索与解析的回执竞争)。

[HappyWan H1-D4 双参考](../deploy/providers/dual-reference.md) 的五秒 480p 16:9 静音报价项使用 dual_reference_to_video，包含 original_audio_sent=true、preserve_original=false 和 enable_audio=false，无 template_id。角色图和含音轨的完整原片仅在确认后送模。能力和预估的 original_audio_consent_required=true 不代表授权。两秒无音轨的 H1-D3 无上述音轨声明。原审批请求体与幂等键不变。
