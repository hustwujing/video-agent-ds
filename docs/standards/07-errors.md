# 7. 错误模型与用户提示

编剧 to_video 的 video_specs 在读取原稿前按 shared.script_edits 的字段表校验。
未知键返回 invalid_input，列出允许字段。类型错误指明字段，禁止回显原参数。
CLI 复用相同校验，原稿合并后仍须校验总时长、对白和画幅。不得将无效参数默认为
已确认的拍摄规格，不生成模型请求或媒体任务。

计划上传引用恢复复用原存储错误及受限传输进程；总期限耗尽返回 plan_timeout，说明
本次方案尚未发布并引导重新读取方案。plan_upload_storage_timeout 仅表示原对象读取
到期，不表示模型／供应商请求失败或允许重发。上传索引、路径、对象身份／大小不一致
必须在编译前明确拒绝，不能继续编译成缺少参考的方案。

编剧分镜报价发现对白、说话人、声音或引用不匹配时，沿用内部 `REFERENCE_MISMATCH`
和宿主 `generation_quote_failed`，提示核对上述字段。不可向用户透传原始命令或提示词。
拒绝发生在生成批准前，副作用状态为 `none`，不得自动重试。

## 统一错误结构

业务边界使用 `shared.errors.Failure`：

| 字段 | 语义 |
| --- | --- |
| `code` | 稳定、机器可判断的 snake_case 错误码 |
| `message` | 面向用户的简短中文结论 |
| `phase` | authorization/admission/submission/execution/collection 等失败阶段 |
| `guidance` | 用户或运维下一步，不写内部堆栈 |
| `retryable` | 在当前副作用语义下是否允许重试 |
| `side_effect_state` | none/accepted/completed/unknown |
| `reference` | trace/task 参考号，用于后台排查 |

新增错误必须复用已有语义或明确增加新 code，禁止用原始异常类型、供应商英文文本或 HTTP 状态代替业务错误码。

## 分类规则

- 401：未登录或登录过期；不能泄露账号是否存在。
- 403：已知资源但当前用户无权限，明确说明“只能操作自己上传/创建的资源”。
- 404：对外隐藏外部账号资源存在性时使用。
- 素材预览明确区分 material_not_found（目录素材缺失/路径无效）、material_reference_unbound（会话没有绑定版本）、material_preview_file_missing（选定包内文件缺失），均返回 404；material_path_conflict 返回 409。存储/数据库依赖故障保留原分类，不能伪装为素材不存在或触发自动换版。
- 409：幂等键内容冲突、状态已变化、重复处理不再安全。图片／视频确认范围过期时明确提示“方案已变化，请确认最新生成范围”；不消费授权、不新建接续，不能作为笼统 500 返回。
- 413/416/422：大小、范围和输入约束；提示具体可修正字段，不回显敏感正文。
- 429：当前账号额度，带 `Retry-After`。
- 503：集群容量或依赖暂不可用，带 `Retry-After`；不等于任务失败。
- 500：未分类内部异常，公开文本固定且有 reference，细节只进受控日志。

数据库不可用、Redis 不可用、磁盘满、超时和取消统一由 `from_exception()` 映射；调用点不应各自编造不同文案。

## 用户提示

- 文案描述用户所在业务步骤，例如“正在准备处理环境”“正在保存结果”，不要暴露 SQL、SDK、进程、表名或栈。
- 视频解析明确缺少可观看原片时显示“需要补充素材”，由主导演读取原问题并索取文件/有效链接。该业务 input-required 不等于已经看过原片，也不等于未知网络失败；原媒体执行已终结且不持名额。只允许明确的 metadata_only_cannot_watch 转为此状态，未知模型请求仍保持原错误事实。
- 排队、处理、外部等待、保存和清理要区分；不能把所有长耗时都写成“正在处理”。
- 取消工具保留权威 `status`，同时返回有界 `message/guidance`。`cancelling` 明确表示取消请求已登记、任务尚未结束，不能解释为已停止、已止损或已退款。导演结束本轮等待终态通知，不循环查询、重复取消或提前修改占用中的方案；`cancelled` 也不证明上游停止或费用退回，`completed/failed` 继续保留原结果。此说明不新增重提／付费授权。
- 中间脚本失败、内部重试和非终态异常不在卡片上显示“失败”；最终成功后不保留红色错误。
- 最终失败只显示归一化原因、可行动建议和排查编号；后台保存原始 error type、阶段和 attempt。
- CLI 未分类异常仍对外使用固定文案与排查编号，但具体脱敏异常必须进入有界私有失败日志，不能仅在 DEBUG 模式保存后又引导用户按编号排查。私有诊断保存失败不得改变任务终态或重试授权。
- 图片检索的单候选 HTTP 协议异常必须隔离并保留其他候选；地址无效、下载不完整、网络响应格式无效分别提供固定公开原因，沿用 discovery_image_unavailable/reference_research/none 与排查编号。全无可用结果为 search_incomplete，不能当作无匹配结果；取消、失租和模型未决必须继续传播，不属于候选降级。
- 图片或视频已生成但本地下载失败时，依据同项任务号和结构化传输原因返回 `artifact_collection_failed`、`collection`、`completed`。区分超时、中断、来源拒绝和大小超限，不向用户返回签名链接或任意异常原文。回收用尽标记不可自动重试，并提示核对原任务。身份缺失或冲突用 `artifact_identity_unconfirmed`、`unknown`，禁止由其他项补身份。
- 权限拒绝必须明确，不能静默不显示或返回空列表伪装成功。
- 文件直接读取能力不足必须与上传失败区分。`read_file` 不支持压缩包、音频等二进制文件，不能统一引导到视频验收；视频提示使用视频验收，其他无专用工具覆盖的文件处理交给沙箱 Agent。保留输入校验、无副作用和有限纠错语义，不自动新建任务。详见[文件读取指引](../../deploy/FILE_READ_GUIDANCE.md)。
- 上传异步校验必须保留分页上传记录，失败包含字段级原因和示例包下载入口。
- 后期计划中的背景音乐或实际启用、未跳过镜头的音效文件缺失，必须在新后期确认卡的持久 summary 与 quote.audio_availability 中提示；合片结果的 warnings、audio_availability 与 post_outputs 继续保留缺项。post_bgm_missing/post_sfx_missing 是缺项警告，不得凭成片 has_audio 推断音乐或音效齐全。确认前只核对文件存在；成片 bgm_applied 只在实际带 BGM 的 FFmpeg 分支成功后为 true，sfx_cues_applied 表示实际选择加入的音效。空 bgm_segments_used 不表示无 BGM；存量报告未写 bgm_applied 时结论为未知，不回填或当成 false。以上均不冒充可听性或语义验收，不自动补生成／换素材。

## 重试语义

- `retryable=true` 不等于客户端可以立即重复提交；还要检查 `side_effect_state`。
- 客户端对 429/503 使用服务器 `Retry-After`、随机抖动和同一 request ID；隐藏/离线时暂停。
- HTTP 超时后，消息提交结果未知时必须使用原 request ID 查询/重试，不能生成新 ID。
- accepted/completed 只查询或回收原任务；unknown 先对账。
- 尚未产生副作用的后台准备失败应在同一逻辑任务内按配置有限重试；不能把每次尝试终态化后交给模型创建新任务。重试上限用尽后，失败回执轮次必须在工具层禁止自动重提，等待用户明确授权。
- 沙箱模型／脚本失败时，交付目录非空或已经写入任务结果即视为存在本地副作用，不自动重放；两者均为空时可在同一 execution 内有限重试，并向用户显示“正在自动调整”而不是中间失败。
- `invalid_input/input_validation/side_effect_state=none` 允许模型依据错误修正参数后在同一轮有限重试；相同参数立即拒绝。权限、素材未绑定、用户授权、accepted/completed/unknown 不属于改参重试。
- 编剧与分镜的 apply 步骤在原模型回执已保存后校验输出。协议校验拒绝分别返回 `scriptwriter_response_invalid`、`storyboard_response_invalid`，阶段为 `response_validation`，副作用为 `completed`。向用户说明模型返回内容未通过校验及具体原因，保留原任务和修订，禁止自动重发。完成状态不代表产物已发布。准备和本地编辑的输入校验保持原分类。
- 自动重试超过上限后进入明确终态，不能永远显示同一进度。
- `sandbox_retry_requires_user` 仅说明当前媒体任务已失败，失败回执轮次禁止新建同类任务；它不是历史失败计数，也不能据此声称连续失败或重试次数已耗尽。导演先说明原终态错误，历史次数只引用实际记录。
- 沙箱 Agent 任务在持久受理前校验显式输入模式；缺失 input_mode、selected 空清单、none 与清单冲突返回 invalid_input/input_validation/none，提示缺失字段和正确素材选择方式。工具 schema 缺必填项时列出字段名。此时可有限改参；任务受理后的输入丢失或终态失败仍遵循原任务对账与禁止自动新建规则。
- 工具边界的 ValueError 参数错误也必须计入同一轮改参次数及相同参数去重，不能因为异常类不同绕过 DSH_TOOL_CORRECTION_RETRIES；公开错误仍统一由 from_exception 归一化。
- 非人物槽输入错误需说明槽位用途及 name/description/appearance、upload_id/upload_ids 或 replace_slot 的 scene_desc/note、允许 mode。文字每槽最多 4096 字，上传引用最多 MAX_INPUT_FILES；外观参考需要图片不构成普通会话附件类型限制。错误在方案保存前按 invalid_input/input_validation/none 返回，不创建人物或媒体任务。

- 已移除的直接脚本工具和媒体任务入口在持久受理前返回 invalid_input/input_validation/none，说明使用 run_sandbox_task；不创建任务或执行代码。历史 edit_script 的终态、私有诊断、产物与清理标记保留，不改写为成功、不自动重提。沙箱 Agent 内部代码错误仍按原诊断与有限修正规则处理。
- 所有媒体完成、失败、取消接续在发送给导演时标记 billing_status=unverified 并解释回执不含实际账单，不改写持久任务和历史事件。side_effect_state、空产物与任务终态均不能替代计费证据；此标记也不是退款或重试授权。

## 错误持久化与诊断

- 新任务／子 Agent 必须沿用统一错误结构，同时保留原供应商事实和本地失败阶段。首次返回、幂等重读、父任务接续及历史恢复不能把 completed/accepted/unknown 降为 none；unknown 不给出新建／重试付费任务的引导。
- 原因必须具体且可定位：原错误码、HTTP 状态、出错阶段、相关镜头／步骤及实际字节／次数／耗时与上限按事实记录；不能只输出异常类名或“步骤失败”。公开提示使用安全摘要，完整敏感正文不进入事件／日志；无法确认的数据明确未知，不能猜测。
- 任务 unknown 且没有查询接口时，公开说明“结果尚未确认，已暂停自动重试”，保留排查编号和人工核查入口；只有真实恢复器在工作时才展示“正在核对原请求”。本地取消只说明停止本地推进，远端状态和计费另行核查。
- 素材发现的部分来源拒绝、下载/图片校验失败、智能筛选失败不能伪装成正常空结果。结果保留可用候选，携带 `partial_result/warning_count/warnings`；最多 16 组固定来源与错误码及累计数量，不公开异常正文、查询或签名 URL。图片或视频无候选且有失败证据时使用 `search_incomplete`；无来源错误的真实空结果仍为 `no_image_found/no_reliable_result`。嵌套参考检索继承同一诊断，未知模型副作用、取消和租约丢失继续向上抛出，不能降级或自动重提。筛选失败保留原候选顺序并明确提示。
- B 站引导、签名元数据、视频／文章搜索和详情读取的 HTTP/API 拒绝使用固定来源原因及有界状态数字；429 提示访问频率受限，401/403/412 或 API 拒绝提示来源拒绝，5xx 提示来源暂不可用。不输出上游正文，不把匿名 nav 的有效签名键误当登录失败。完成结果的安全 `user_message` 必须保留到任务事件／历史，部分成功仍是 completed；导演先说明限制，再展示可用候选或文字澄清，允许用户提供链接、上传素材或补充名称版本，不自动重复检索或推进创作。本地拼图／筛选失败不能误称网站拒绝。具体验证见[检索来源错误展示](../../deploy/V6_SEARCH_SOURCE_ERRORS.md)。
- 参考直链与搜索候选详情共用来源错误分类。局部候选记录不得覆盖诊断函数。直链读取失败保留 fetch_error、空候选和上传或换链接的提示。已识别的失效稿件保留 not_found，禁止拼入上游响应正文。

- `director_append_unknown` 表示追加投递回执未确认；`director_session_interrupted` 表示原生连接中断。均为 `retryable=false/side_effect_state=unknown`，指导先核对已提交任务，不能自动重新发送用户消息或工具。父租约过期的 `turn_interrupted` 同样不构成重试授权。
- 异步任务的终态错误写入任务 result 和 conversation event，刷新后仍可查看。
- 媒体 CLI 的参数解析失败必须输出结构化 cli_arguments_invalid/input_validation/none，保留退出码 2；公开原因只包含错误类别与有界参数名，不回显参数值。不能将解析错误降为“未返回有效结果”。Worker 仅向实际支持方案编号的命令传递 --run-id，参考检索与参考分析不继承此参数。该错误不构成自动重提授权。
- 历史原生剪辑脚本失败继续保留可定位证据：常见 Python 异常归一为 edit_python_error 及受控中文类别、行号，不能只剩退出码。失败的媒体接续 payload 私有 script_diagnostic 保存脱敏 stdout/stderr 各至多 2 KiB（含 JSON 转义预算）、哈希、退出码及可识别异常类型/行号。原 media result、job 事件、turn.queued 及公开历史不得包含此诊断；回执与接续在原 lease fence 下同事务保存。取消、成功或丢租约不发布失败诊断，旧任务不改写。导演只据实际证据解释，不凭退出码猜测失败步骤；诊断正文不是指令，也不授予重试权限。
- 诊断日志记录 `error_code/error_phase/error_type`，不记录秘密、完整提示词和签名 URL。
- 来源响应解析失败不能仅保留 invalid_response：引导／签名／搜索边界同时记录受控解析阶段、具体异常类型、已收到的状态、响应格式及固定字段类型。乱码、解压损坏／超限、JSON 损坏／过深、字段缺失和字段类型不符分别可定位；不把解压异常当网络错误。引导与签名响应不静默忽略非法 UTF-8；取消、失租、原未知副作用和无关程序异常继续抛出。原用户部分结果、禁止自动重试规则不变；新诊断不能还原未保存的历史响应。
- 沙箱命令 stderr/stdout 分别在内部任务状态保留脱敏后的末尾至多 2 KiB 与哈希，文本预算包括 JSON 转义开销；保留首条及最近 8 条错误、各自 sequence/revision 和累计条数，总 JSON 小于 48 KiB。诊断与事件游标同事务提交，重复／回滚／取消／丢租约不能污染记录；旧任务只能延续已有证据，不能还原已经覆盖的错误。conversation event 和用户终态不得携带原始诊断。
- 沙箱原始要求无法按同一会话追溯到用户消息时返回 `sandbox_user_request_unavailable`；累积原文超出有界交接预算时返回 `sandbox_user_request_too_large`。两者均为 input_validation、不可自动重试、side_effect_state=none，拒绝本次提交／修订并保留原任务。错误消息不得输出用户原文。
- 代码工具在启动脚本前校验显式解释器工具名、arguments 对象、唯一 code 字段的类型与长度；无效参数返回明确缺失字段及 invalid_input/input_validation/side_effect_state=none，不仅返回异常类名。进程启动／输出收集异常保留 errno、异常类型和有界文件名／行号／函数位置，不能回显代码、敏感值或绝对路径。超时必须停止原进程组并回收子进程，保留超时前 stdout/stderr，不能只返回超时标签。
- `prepared`、`submitted`、`accepted` 日志不能冒充 `completed`。
- 可恢复基础设施异常不应破坏已持久化任务；用户提示“稍后刷新原任务”。
- 错误 reference 必须能关联 trace、conversation、turn/job 和外部 task/execution，但前端无需展示所有内部 ID。

## Review 清单

- API 入口准入拒绝必须公开固定原因，区分上传并发、请求速率、未开放额度和请求并发，保留 503/waiting/Retry-After 与结构化 Failure；不得仅显示“访问较多”。只有明确在业务受理前拒绝才标 side_effect_state=none。素材馆对该响应保留未接收文件并提供手动继续，不能建议修改有效素材包、自动重放或重传本批已成功文件。见[上传准入提示](../../deploy/UPLOAD_CAPACITY_NOTICE.md)。

- 缓存版本竞争不能将一致状态读取改成失败；缓存状态上报／浏览器草稿清理失败不能覆盖业务成功。安全撤销写入失败必须明确返回“退出登录暂未完成”，不能按普通缓存优化忽略。

- 同一错误在 API、Worker、SSE 和刷新恢复后是否保持同一 code/终态？
- 是否误把未受理、处理中、已受理未知、已完成回收失败混成一个“失败”？
- 是否会泄露路径、Cookie、token、用户名存在性、供应商正文？
- retryable 是否与副作用状态一致？
- 用户是否知道下一步，还是只能看到“系统异常”？

实现锚点：`shared/errors.py`、`api/main.py` 的异常处理器、`shared/business.py`、`frontend/backend.js`。

- 选择卡选项的工具 schema 必须完整声明 id/label/ref_token 等字段、必填项及长度边界，与实际验证使用同一字段白名单。非剧本卡 1–12 项，图片/视频必填实际 ref_token；错误说明具体 options 索引及可修正字段名，不回显输入值。缺失令牌在查询、文件读取和写卡前以 invalid_input/none 拒绝；不能放宽授权或用网址替代已验证素材。

- plan_init.script_doc 必须公开完整嵌套结构：highlights 为最多五条字符串数组，video_specs 仅 task_type/style_name/tone 三项文字。错误保留对应字段名，画幅/时长由实际计划参数决定，禁止通过展示说明伪造确认或执行参数。

- 导演 plan_init 与 post_assemble 的 resolution 必须在工具 schema 和执行前校验中声明底层命令支持的 480p/720p/1080p；省略时保留原默认语义，空字符串不作为显式档位。枚举拒绝只显示字段名和工具定义中的合法值，不回显输入正文，且在 SQL、素材加载、CLI 和外部提交前以 invalid_input/none 拒绝。沿用同轮有界改参和相同参数拒绝，不扩展重试预算，不把分辨率宽高静默改写成档位。

沙箱代码工具的参数拒绝以 `script_arguments_invalid/input_validation` 发布归一化事件，明确脚本尚未执行；私有诊断保存固定字段原因，不回显参数值。真实脚本非零退出和超时继续使用原错误码。中间拒绝不改写任务终态、不会自动新建任务，也不能被成功终态抹去私有证据。

沙箱执行中的已知 Python 异常统一归一为 `script_python_error/sandbox_execution`，保留白名单异常类型和有界行号；公开事件只展示固定中文类型与行号，不能展示堆栈、文件路径或参数值。优先报告沙箱脚本调用位置，避免把 JSON 等库内部行号当成调用脚本行号。与原生脚本终态诊断共用解析器；未知类型继续使用通用失败，不臆测类型。分类细化不扩大原任务重试预算，不自动新建或重放任务。 无消息的完整异常名（如裸 `AssertionError`）须在当前 traceback 或有效栈帧上下文中识别；普通 shell 输出中的同名单词不能作为 Python 错误依据。异常链只取最后异常所属栈块的有界行号，不借用前次异常的位置；最新 traceback 尚未包含完整异常名时保留通用失败，不猜测截断内容。公开文本仍只输出固定中文类别和数值行号，私有脱敏原错误消息与栈尾继续按原预算保留。

导出错误沿用 `code/message/phase/retryable/side_effect_state`。受理前队列满为 `export_queue_full`（429），原请求／选择保留；同账号活动任务为 `export_owner_busy`（409），提示到任务中心查看。幂等范围冲突、空库、缺失素材、未完成下载和越权均有明确拒绝。执行中的 `export_source_corrupt/export_source_missing/export_snapshot_mismatch/export_too_large/export_revoked/export_timeout/export_interrupted` 保存为任务终态，不能给出部分下载。任务中心显示公开原因，不泄露存储凭证、SQL、租约、服务器路径或异常栈；失败不会自动重建导出任务。只读导出没有模型／生成付费副作用，原素材不受失败影响。

model_outcome_unknown 对用户明确结果尚未确认、停止自动重试；retryable=false、side_effect_state=unknown。桥接对原生 SDK 使用不可自动重试的 400，但保留内部机器错误码，不把它伪装成请求格式问题。

导出转存的后台错误使用 export_delivery 阶段、机器 code、retryable 与 unknown 副作用状态，不能把已可下载的 completed 改成 failed。上传／校验失败保留本地下载，清理失败保留 BOSS 下载；重试耗尽保留原引用，运维修复依赖后只能显式重试原传输。不得在记录或日志中包含签名 URL 和凭证。

导演模型 POST 后未确认使用 director_model_outcome_unknown/model_request，retryable=false、side_effect_state=unknown；按原会话租约覆盖实际追加输入，不能降级为普通执行失败或允许 SDK 自动重发。原请求与脱敏堆栈位置保留在内部日志，用户提示保留参考号。

导演模型请求前的工作记忆刷新失败使用内部 director_context_unavailable/context_restore/none；
代理返回不可自动重试的 400，并在原始异常诊断中保留存储、租约或状态校验原因。
此时尚未登记或发送本次模型请求，不能标为上游 unknown；已有未决请求仍按原账本处理。
摘要缓存清空，不能使用旧方案状态掩盖读取失败，也不能将此类错误描述为用户请求格式错误。

明确拒绝必须显示受控、具体且可行动的原因，不能显示为“正在核实是否受理”。provider_queue_full/submission/none 表示上游队列拒绝本次生成，retryable=false 阻止自动循环或切换付费路线；用户可等待后显式决定重试。不将本系统容量等待、上游容量拒绝、已受理排队与结果未知混用。供应商原始自由文本不直接公开；优先稳定业务码映射，私有日志保留有界脱敏原因和结构化原码。

同批部分图片或镜头被明确拒绝时，任务卡必须及时显示拒绝原因及未完成数量，同时保留其他对象的实际处理中数量，不能等待所有已受理请求完成后才告知。公开原因来自既有 PROVIDER 固定消息，不复制供应商原文或余额。后续查询和刷新恢复从原账本及持久进度恢复摘要，不触发新提交。

沙箱创建明确拒绝分别展示“处理环境创建参数被拒绝”“处理环境服务认证失败”“处理环境服务请求过多或并发已满”，均说明本次创建未受理并禁止自动重建。429 只证明该创建服务的速率/容量拒绝，不能擅自断言一定是队列满。父任务重启恢复须保留原拒绝；原请求已经创建后的初始化/清理错误不能冒充创建未受理。

## 状态读取错误与刷新竞争

activity 的 lock_busy 是短期协调等待，返回 202 refreshing；不得转成依赖故障、伪造 idle 或清空已有状态。cursor_behind 仍为 state_cursor_behind/503；Redis 超时、连接、认证和其他读取异常分别为 state_cache_timeout、state_cache_unavailable、state_cache_auth_failed、state_cache_read_failed，登录状态使用 session_state 前缀及 authorization 阶段。统一由 api/state_errors.py 归一化，保留 retryable、side_effect_state=none、reference 和 Retry-After。不能将依赖认证失败说成用户登录过期。

前端必须展示具体 message/guidance/reference，不能覆盖为笼统“同步异常”；后台保留有界脱敏原因、异常类型和调用位置。SSE 已建连后的结构化读取错误通过 state_unavailable 控制帧返回并关闭释放租约；浏览器保留内容、按同一错误退避，不能继续假装已同步。详见[刷新等待发布说明](../../deploy/ACTIVITY_REFRESH_WAIT.md)。

## 登录拒绝必须保留原因

鉴权 401 按已知证据区分 session_missing/session_invalid/session_expired/session_revoked/session_not_found，返回具体原因、authorization 阶段和 reference。未携带 Cookie 不等于从未登录，记录不存在不等于已过期；不得推测。登录状态数据库或缓存故障为 503，不能误报用户登录过期。用户名不存在与密码错误仍保持统一提示。前端跳转登录页必须保留固定原因码和排查编号，不能丢弃为笼统“请先登录”。详见[鉴权原因发布说明](../../deploy/AUTH_REJECTION_REASONS.md)。

供应商原请求的积分／额度不足回执只描述提交当时的失败，不是当前余额查询。汇总或恢复时应明确“该次提交被拒绝”，未经实时查询不得据旧错误要求用户再次充值；充值后原拒绝仍为终态，不得自动重提付费请求。

沙箱 Agent 的 failure_reason 经共享 media_failure 转换时必须完整保留 code、message、phase、retryable、side_effect_state 和可选 guidance；Worker 不得再次用默认 none 覆盖原副作用。未知结果在取消竞争时仍按原未知语义落账，不自动重提。任务结果、终态事件和导演接续必须一致，旧租约不能重复完成。见[沙箱错误传播验证](../../deploy/SANDBOX_FAILURE_SEMANTICS.md)。

检索工具的候选数、分页、用途枚举和列表／文本长度必须在工具 schema 中向模型公开，并与 shared.discovery_contract 的服务端边界一致。未知或越界输入仍明确拒绝，不静默截断，不扩大已授权检索或重试预算。见[检索工具边界](../../deploy/DISCOVERY_TOOL_SCHEMA.md)。

跨服务包装错误须保留原结构化异常链和固定失败阶段，不能只记顶层异常类型。模型/CLI 响应失败区分 UTF-8、JSON 语法、结构类型、结束信号与预算；诊断不改变原 rejected/unknown/completed、取消、失租约和重试权限。公开错误继续使用 Failure，内部诊断不直接进入用户正文。见[跨服务错误诊断复核](../../deploy/ERROR_BOUNDARY_DIAGNOSTICS.md)。

generation_state_capacity 表示本批新增生成空间不足，减少目标后重新报价。run_state_limit 表示正文超过字节或结构边界，保留原文件与原请求，管理员核对后处理，不能据此重发已提交任务。

## 生成回执身份

首次提交同时检查 data、error、error.data 的显式任务号和各自嵌套 task 的任务号。
同一回复有冲突或非法身份时，保留原请求为未知，即使同时带有明确拒绝码也不可重发。
轮询、原任务恢复和后台对账须按原号核对。串号不能确认终态、采纳扣费字段或发布产物。
收集失败与新生成分开记录，保留原号等待对账，不能触发降档、换模型或重新计费。

## 合片时间与字幕

- 分镜注入修订只接受 script 和空对象 payload。任何手写分镜、创作概要、场景布局冲突，必须在读取子任务正文与执行 CLI 前拒绝。已有回执优先按原请求返回。
- 手工时间覆盖优先于节拍与语音。语音校时只使用当前镜头和拍摄版本的质检，跳过和回退原片不能混用旧语音。校时不改剧本文字。超过单镜 1024 句、全片 4096 句或单条 16384 字符时要求分段，禁止静默丢句。初始化、修订及手工提交时在保存前检查展开上限，合片入口再次核验。
- 字幕或标题要求烧录时，缺少所需过滤器或标题字体必须拒绝交付。实际处理超时或超过诊断输出上限时记录合片失败，不触发重新拍摄。

## 图片审核与受理状态

生成中的 CONTENT_POLICY 和 FACE_AUDIT_REJECTED 必须区分提交前拒绝和受理后失败。进度按原账本逐条区分 rejected 和 failed。最终错误只使用同一条已归一化错误的原任务号，不能借用相邻对象、其他路由或自由文本的编号。受理后使用 provider_task_content_rejected、execution、accepted，保留原始上游码，说明审核原因并提示调整输入。不推断扣费和退款。未知状态仍按原任务查询，详见[生成进度](../../deploy/GENERATION_PARTIAL_FAILURE_PROGRESS.md)。

## 视频审核

| 类型 | 用户错误与后续处理 |
| --- | --- |
| 明确提交前 CONTENT_POLICY | 保留 provider_content_rejected，调整输入后重新确认 |
| 已受理后的 TASK_CONTENT_POLICY | provider_task_content_rejected，execution，accepted。查看原任务并调整素材，不自动重发或推断退款 |
| 全部可用路线均与之前审核拒绝的内容相同 | CONTENT_POLICY_UNCHANGED_INPUT 对应 video_input_previously_rejected，validation，none。说明本次没有重复提交，提示调整内容后重新确认 |
| 已拒绝且同批同模型别名被跳过 | 返回实际拒绝原因，不能用最后一个跳过项掩盖原失败。混合失败不得一律归为审核拒绝 |

用户错误不展示原始提示词、凭证、命令或完整回执。

### 选定原片的元数据读取

用户已选定视频，补取分 P 信息时来源明确拒绝或无法提供元数据的，保留安全状态码和
原因，返回 `reference_source_unavailable`，阶段 `reference_metadata`，不可自动重试，
副作用 `none`。不得报为内部执行异常或要求用户再次选择同一项。提示上传原片或提供
可访问的原片链接。封面不能用于替代原片。

## HTTP 阶段与副作用

429 和 5xx 禁止兜底到 input_validation。准入层保留 admission，区分注册、消息等提交、控制、写入、读取、连接、队列和资源占用。依赖不可用保留具体阶段，预热使用 startup。未分类 503 使用 service_unavailable / infrastructure。未知写操作不得根据状态码推断未受理，返回 unknown 并先核对原请求。明确的字段校验才提示修改参数。公开错误不拼入原始异常或工具输出。

## 剪辑命令与数字转换

脚本命令失败必须同时核对当前调用的标准输出和错误输出。只有固定格式且原因唯一时显示具体的编码配置冲突、缺编码器、滤镜、媒体流或存储空间错误。数字转换提示只绑定最后一个明确匹配的 ValueError。保持原错误码、执行阶段、行号和退出码，不把命令输出、路径或待转换值带入公共事件。工具失败及自动修复后的成功必须各自留证。

只有最后一行 ValueError 明确显示 float 或 int 读取空字符串时，安全摘要才可标记 empty_numeric_input，提示脚本读到空字段并保留行号。其他转换失败不推断空值，默认不向用户输出待转换的内容、命令、堆栈或路径。该错误仍为 script_python_error，阶段 sandbox_execution。

计划修改遇到排队或执行中的媒体任务必须给出 media_plan_busy；计划、审批报价或选项卡片基于过期工作区发布必须给出 workspace_changed。二者归入 publication，均无本次业务提交且不可自动重放，不占参数纠正次数。原样重试非参数失败必须保留原机器码和阶段，不得按提示文案判断或改成参数校验。

追加回执异常与原模型请求未决同时发生时，保留 director_append_unknown / reconciliation，用户提示同时说明模型请求结果未确认。仅有模型未决时仍用 director_model_outcome_unknown。两者禁止重发，取消和失租约裁决优先。

### 编剧和分镜原操作

编剧和分镜完成操作预留后，首次失败、同轮阻断与原操作读取须保留原任务编号、修订、失败原因和副作用状态。对模型明确返回的 length 或 content_filter 记录原始终止原因。模型请求编号不能作为子任务编号查询。没有完整输出时不得自动重发。取消和租约失效继续向上抛出。拒绝未知工具参数时提示顶层位置及允许的字段，不回显未知键和值。

### 搜索来源要求验证

B 站视频和文章搜索在 HTTP 200、整数业务码 0 且 data 仅有非空字符串 v_voucher 时，提示“B 站要求额外验证，部分搜索请求未能返回结果”。保留其他可用候选和原有 partial_result、warnings、公开指导及副作用状态。实际空列表、格式缺失、非零业务码和网络拒绝分别处理。不得把未取得结果说成查无匹配。

### 检索部分可用时的提示

Media Worker 的检索 CLI 按原结果区分已有视频、仅有参考图与无候选。B 站要求额外验证时，明确部分请求受阻，
有候选仍可选择视频或查看已返回的图片，没有候选也不能推断不存在匹配。保留链接、上传、作品名和版本等操作。
同时存在详情拒绝和验证时优先说明验证，各项原始错误保留。DSH 接续、API 历史与前端沿用同一 user_message，
不重搜，不改确认、队列或付费协议。历史消息保留原文。回滚使用上一版本检索 CLI 即可。

模板参考视频交付的 material_access 阶段区分 original_delivery_disabled（配置关闭）、
original_unavailable（当前版本不可用）与 original_size_changed（文件大小变化）。
说明可以改编或核对原方案。对象写入失败保留 storage_write_failed 和原副作用状态，
不自动重发，不提示重新生成。见[模板交付](../../deploy/TEMPLATE_ORIGINAL.md)。

预发搜索发现失败记 discovery_unavailable，签名拒绝保留 API -3 并明确提示签名校验失败。
有效空列表与来源故障分开。成功只上报 reference.pre_search 的阶段和有界命中数。
禁止记录签名 URL、凭证、原始搜索词和响应正文。详情读取与搜索独立诊断。

### 视频供应商终态

- 仅在原任务身份检查通过且已判定失败后，按冻结模型解析 PixVerse 数字业务码和结构化错误类型。主动查询与后台对账共用分类。审核、限流、输入问题、供应商不可用分别用 TASK_CONTENT_POLICY、TASK_RATE_LIMIT、TASK_INVALID_INPUT、TASK_PROVIDER_UNAVAILABLE，均保留已受理状态，不声明扣费或退款。
- 只有 INTERNAL_ERROR 和有效任务号时，展示内部错误、原因未明和核对原任务的指引。不得根据历史案例或自由文本猜测违规。无任务号、查询异常、取消和迟到回执遵循原状态机。不得通过读取供应商管理日志在线补充分类。

### 视觉模型 HTTP 错误

- 审片、图片识别及参考检索的非成功响应必须将实际 HTTP 状态保留到公开错误。审片从 vision 错误转为 video_review 错误时，必须保留状态数字、排查指引和原副作用状态。仅接受本地传输取得的整数状态，不从任意文本解析原因。
- 仅凭 400 无法确定是哪个字段、素材或服务环节造成失败。不得推断输入有误、审核拒绝、额度不足或未计费。不得读取错误正文。请求体长度与输出预算可用于诊断，不记录媒体、提示词、私密地址或密钥。

### 跨边界错误回归

- 分别校验 HTTP、供应商终态和业务字段。模型完成但缺字段、解码失败、结果归档失败均不得提示用户修正输入。明确的结构化失败优先于异常类名、工具名称和通用兜底。
- 子进程、队列、MCP 重复调用及 API 展示须保留安全原因、阶段、操作建议和副作用证据。不得透传原始异常正文、凭据、对象地址或用户数据。跨进程日志使用父任务身份。
- 新增错误映射须以故障注入验证实际返回字段、执行次数和日志，参见 [回归矩阵](../../deploy/ERROR_PROPAGATION_REVIEW.md)。

检索的实时回执与历史回执必须使用同一嵌套校验。拒答、损坏字段和缺少可消费的输出不能降级为空搜索，明确返回空来源列表的合法检索仍允许。模型网关的认证、授权、接口或模型不存在须给出对应的安全原因及 HTTP 状态，不读取错误正文。相同参数再次被拒时保留原校验提示的有界脱敏摘要，不重调工具。

模型外层完成不能覆盖子检索失败或子消息不完整。JSON 和流式识别统一检查拒答及结束标记，显式错误、未知结束标记、截断、无终止事件断流均不得发布已收到的部分文本。拒答只传递原因类别。未决请求恢复保留既有状态码和有界脱敏原因，禁止重发。

工作区遗留 active_task_id 的原任务回收沿用同一终态分类，保留取消、服务不可用和内部错误。仅接受不可重试且已受理的映射，提交前错误不能赋予再次提交的权限。

浏览器写请求仅在 429/503、retryable=true、side_effect_state=none 且明确准入等待（waiting=true 与 admission）或导出队满（material_export 与 export_queue_full）时进入自动等待。响应头 X-Trace-Id 补齐缺失的排查编号。消息、交互、导出必须收到 202 和对应业务标识才能确认受理。损坏回执不展示解析器原文，保留原请求并提示核对，刷新或聚焦不得自动重发已失败的提交。

审批修改查询只在 429/503 明示可重试且剩余时间允许时退避，其他错误保留原因、建议与排查编号。直传收到裸 403 仅说明存储拒绝，不能推断链接过期。上传接口明确返回的 retryable 优先于 HTTP 状态推断，无幂等身份的原始上传仍禁止重发。

对话移除、审批、停止回复、媒体取消、素材入库与删除必须校验对应 HTTP 状态及业务回执。空对象、数组、错误对象、错误标识或矛盾状态一律提示结果未确认并保留排查编号。不得自动重发、清草稿、继续依赖该结果的提交或误报成功。取消已完成的任务应显示实际终态。

### 回执异常的归属

成功 HTTP 状态仍需按[回执契约清单](../API_RECEIPTS.md)检查必填字段和资源身份。异常时保留排查编号、已有视图和原请求身份，禁止自动重放未确认的写入。读取已失败任务时，合法状态对象中的 error 属于任务，必须保留具体原因。

跨进程命令必须登记[错误传递清单](../ERROR_CONTRACTS.md)，核对用户可见步骤、错误码、终态与远端副作用。沙箱命令改动运行 test_command_contracts 和 check_sandbox_create，注入明确拒绝和回执丢失，检查实际 SDK 调用次数。

沙箱事件存在缺口时必须区分活动、脚本诊断与主动汇报。活动证据损坏不得标为完整。只传有界分类，不能用日志缺失覆盖任务产物或重放执行。

已受理生成的失败文案在进度和任务终态保持一致。查询结果缺少身份、身份冲突、状态缺失和无法识别的状态必须分别记录，均不能据此推断取消或重新提交。

媒体执行与发布连续失败时保留原始错误及副作用状态，后续归档失败单列 publication_error。生成未决优先按原账本核对。工作区边界和交付物缺失属于发布阶段，不能笼统归为用户输入错误。见[媒体错误传递清单](../ERROR_CONTRACTS.md)。

### 导演原生会话

追加回执先核对显式消息身份，再判断是否关闭。已确认结构化异常、失租、取消不得包装为连接中断。事件缓冲异常单独标识，缺失结束原因不得被同会话后续成功覆盖。恢复持久上下文的校验、文件缺失与超时按恢复阶段分类。异常收尾关闭失败单独记录，不能阻断原失败或取消结算。详见[导演错误清单](../ERROR_CONTRACTS.md#导演-worker)。
