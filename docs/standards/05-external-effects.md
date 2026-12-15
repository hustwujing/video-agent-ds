# 5. 外部调用与副作用

## 必须显式描述副作用

所有模型、生成供应商、沙箱、BOSS、Milvus、远程上传/下载调用必须在设计中回答：

- 请求幂等键是什么？
- 成功回执或远端任务 ID 在哪里持久化？
- 超时时副作用是 none、accepted、completed 还是 unknown？
- 进程在写请求后、写回执前退出，恢复者如何查询原操作？
- 取消和迟到返回如何 fencing？

`Failure.side_effect_state` 是协议字段，不是提示文案。允许值的语义必须稳定，不能把 unknown 当普通 retryable。它也不是实际账单：失败、无产物、清理完成或 none 均不能证明未计费，沙箱准备与执行和模型请求可能已有费用。媒体接续明确标记账单未核实；没有实际账单不得声称免费、止损或退款。

## 通用调用顺序

1. 在本地事务创建唯一 attempt/request/execution 记录，提交后再发远程请求。
2. 远程请求携带稳定幂等键或可查询业务标识。
3. 获得远端 ID 后立即以 CAS/fencing 写回原 attempt。
4. 后续轮询只查询该 ID；完成后校验回执、size、hash、revision 和预期交付。
5. 本地结果事务成功后才发布 completed 事件。
6. 资源回收失败进入独立 cleanup，不回滚已经交付的业务结果。

远程调用不能放在持锁事务内。需要远程 HEAD/校验时，先无锁读取票据，事务外调用，之后重新锁定并比较票据未变化。

## 当前幂等身份

- 浏览器消息：`request_id → dedupe_key`，同 ID 不同正文返回冲突。
- 工具调用：turn + call key 的 `tool_receipts`。
- 生成：job/request key、provider task ID 和 receipt；完成结果按上游 ID 去重。
- 沙箱：job、attempt、allocation token、execution ID、execution revision 和 capability hash。
- BOSS：不可变 object ref、size 和 SHA-256。
- 素材发布：item/version、release revision/change sequence 和 doc hash。
- Milvus：版本化物理 collection + alias；SQL 保存实际已发布 collection。

## 超时

- 区分 connect、read/write、pool、命令执行和总墙钟。底层 SDK 参数不等于完整业务阶段墙钟。
- 流式心跳、空帧和状态事件不能无限延长总 deadline。
- 外层调用超时必须覆盖内层预算并预留回执/清理时间；配置验证应拒绝明显矛盾值。
- 超时后先停止授权/续租，再按副作用状态决定查询、回收或重试。
- 超时错误必须保留原 attempt/task ID 供排查和恢复。

## 生成供应商

- 后期合片当前只支持整片范围。`request_approval(phase=post)` 必须在创建确认卡前拒绝非空 `shot_ids`，提示移除该参数；不能生成后续 `post_assemble` 永远无法消费的局部授权，也不能静默扩大已有授权范围。历史局部确认记录保留，不能自动消费或改成整片授权。

- `provider_attempts` 在提交前记录状态；accepted/unknown/submitting 都计入在途额度。
- 上述在途量及一分钟提交速率包含归档记录；对话删除不能改变已经发生的外部请求。准入继续持有全局 provider mutex，在现有 state/created_at 索引范围内最多读取对应限额条数。不得以重新提交、清空账本或恢复父任务的方式处理历史未知请求。
- 删除对话在 API 和后台分批/最终清理两层阻止未决请求；非锁定检查依赖父对话已禁止新任务、终态不会被迟到受理回执降级的契约，避免删除作业与 provider/对话间反向持锁。
- 无 task ID 的未知提交不能直接重提；先查询供应商可用记录或进入人工核对。
- 明确授权放弃历史未知请求的运维清理使用 `closed_unknown`，表示“人工关闭、外部结果仍未知”，不表示供应商失败、未受理或未扣费。仅由停写维护脚本按准确主键、原行摘要、终态无租约父任务及授权记录转换；先完整备份，最多 100 条且同事务。保留原请求键、错误、回执、业务记录和软删除标记；在途额度与删除阻断解除，一分钟提交速率仍保留原记录。普通软删除与自动超时不得触发此转换。原请求仍禁止提交／切备用路由；迟到回执只补原证据，不重开状态或覆盖已有计费字段。详见[人工关闭流程](../../deploy/PROVIDER_UNKNOWN_CLOSURE.md)。
- 无 task ID 也必须将响应 data／error.data 中允许的 node_id 和计费字段保存至原 request_key 的 receipt；使用现有字段白名单和长度上限，不保存原始错误正文、prompt 或凭证。节点 ID 仅是对账证据，不等于任务已受理、已失败或未扣费；不能据此释放未知占位或切备用路由。
- 若原 Worker 已丢租约，迟到部分回执只按原 job/request_key 唯一键锁定既有账本并补缺失字段，包含已归档账本；不修改 state/task_id/父任务，不覆盖已保存计费字段，节点身份冲突明确拒绝。原持租事务先退出再补证据，禁止形成 provider→media 反向持锁；日志在持久化前保留安全证据，后续仍抛 LeaseLost 终止旧执行。
- credits/费用估算不是账单，不得作为重复扣费判断的唯一依据。
- `run-get` 返回的 budget 是派生费用估算，必须按当前任务绑定的素材版本／价格策略计算，不能信任旧 run_state 缓存中的缺失或过时单价。只刷新返回值，不改历史文件、已消耗费用、Take、SQL 确认或付费授权；新确认仍走原范围和幂等校验。见[报价恢复验证](../../deploy/GENERATION_QUOTE_REFRESH_20261215.md)。
- 已完成但下载失败只重试产物回收，不创建新版本。
- 供应商迟到的受理回执仍要登记到原 job/request_key，避免租约接管后丢失 task_id；这不赋予旧 Worker 推进任务的权限。回执不得降级终态、覆盖已知 task_id 或最终账单字段；完成／失败更新仍验证当前租约。
- 供应商内部排队不展示为“本系统排队”，日志记录为处理阶段。
- 批量镜头收到带原 task ID 的 `PROVIDER_PENDING/COLLECTION_FAILED` 时，只挂起当前轮次等待／回收，不能当成整批致命中止而取消后续镜头的查询。所有已批准目标继续受单任务并发、集群在途及提交速率限制；原请求只按原身份对账，真正的致命错误仍中止尚未启动的工作。

## 沙箱与模型

- 配置专属模板时，DeepSeek、Claude、Codex 均执行模板内置 Harness；不得上传本地旧客户端覆盖新镜像。模板升级必须核对真实版本、启动／安全参数、文件交付和回收，发布前后检查受理时冻结的模板引用；旧模板仍被非终态任务使用时不得删除。宿主导演 SDK 与云沙箱 SDK 独立固定和验证。

- 模型能力令牌绑定 job、execution、harness、model、revision、过期时间和预算。Claude 使用原生提示缓存，网关仍按实际 usage 和统一缓存权重结算，不增加任务预算。沙箱桥接把网关明确标记的永久预算耗尽／上下文超预算 429 转为客户端不可重试的 400，保留原 issue；供应商临时限流 429 保持原状。Python 工具包通过任务 PYTHONPATH 提供，隔离解释器须显式加入受控 helper 路径，不能将忽略环境路径误判为镜像缺包。
- 准备超时只有在 `execution_id` 为空时可重建沙箱；先删除或隔离旧 attempt。
- 修订更新必须递增 revision；旧执行只能结算它已预留的预算，不能重新获得授权。
- 沙箱任务必须声明 input mode、result mode 和 expected artifacts；宿主独立核验每个文件。
- 生产脚本工具包的透明文字卡通过 Linux FFmpeg drawtext 与经 fontconfig 验证的中文字体生成，不能依赖未下发的桌面渲染器或 Python 图像库。能力探测与渲染使用相同字体选择；缺少字体／滤镜、越界或渲染失败必须明确失败，不能交付空白卡。单批至多 32 张、每张至多 8,388,608 像素／4096 字／64 行、全批至多 67,108,864 像素／16384 字，顺序单线程渲染共享 30 秒墙钟；只写当前工作／交付目录和声明的主输出。
- 沙箱代码工具按解释器提供 `execute_python`、`execute_bash`，参数仅为有界 `code`；工具名确定解释器，每次调用是独立进程，导入／变量不跨调用保留，只有工作目录文件保留；要求自包含脚本和完整导入。不猜测源码语言、不静默回退到另一解释器。旧 `execute_code` 不再暴露或执行。参数拒绝发生在创建脚本进程之前，不重放任何已执行代码；原任务预算、deadline、进程组回收与修订 fence 不变。
- 自定义剪辑和任意类型文件处理统一持久提交 `agent_edit`；导演只提供目标、所选素材和验收标准，沙箱 Agent 基于自己的实际环境编写、执行和修正代码。`run_edit_script`、直接脚本 CLI 与本机/云端无 Agent 执行器已移除；历史 checkpoint 不能恢复旧入口，禁止用未知任务类型绕过准入。
- 原生剪辑输入以 workspace_paths/upload_ids 显式选择；这些字段不绑定 role。脚本优先用 require_input(ref="workspace:<所选路径>" 或 "asset:<附件ID>")，suffix 仅用于唯一匹配。通用沙箱 input_refs 的 role 不能照搬为剪辑标签。两种 helper 保持完整引用、返回 Path、只查授权清单且严格唯一，任意类型及空文件均可作为输入。完整 ref 保留所选路径最多 1000 字符加 workspace: 前缀的 1010 字符边界。
- 新脚本在持久受理前校验 128 KiB 和 Python 8192 AST 节点边界、语法及可判定的顶层直接字面量选择（含导入别名）；未绑定 role、未选 ref、省略选择条件但无法唯一匹配、或原文件名已能证明 suffix 多匹配时必须拒绝。此检查不执行脚本、不推断或增加素材、不读取附件正文；suffix 未匹配原文件名不能直接判无文件（远端会重命名并规范化扩展名）；动态参数、嵌套调用、别名重绑定、Bash 仍依赖运行时授权清单校验，不能冒充完整静态证明。
- blocked/missing input 不能用占位文件或无关素材伪装成功。
- 沙箱处理与回读验收应合并有界脚本，避免逐字段反复模型往返。音视频按约定格式及合理编码误差核验；用户明确要求的像素、尺寸、留白和字节保持仍精确检查。已通过检查只有在产物改变或有新失败证据时重做，全部通过立即提交回执；不能用反复转码消耗原任务时限。
- 沙箱模型执行失败后，只有在同一 execution 内未写终态回执、交付目录为空且错误明确属于脚本或无副作用临时模型错误时，才允许按 `SANDBOX_AGENT_RETRIES` 自动调整；重试共享原任务时限、模型预算和 capability，不新建媒体任务或沙箱。原始 stdout/stderr 只保留经过脱敏和字节截断的内部诊断，用户事件继续使用归一化错误。

## BOSS 与文件传输

- 上传使用签名意图和短期 ticket；完成确认重新校验归属、过期、size/hash 和票据版本。
- 下载/导出限制重定向、总字节、socket 超时和总时间；临时文件在数据盘。
- 先写 staging，校验后原子 rename；失败不能覆盖已可用版本。
- 公网对象 origin 必须是 HTTPS origin，不允许携带用户信息、路径或查询。

## Milvus

- 远端写入期间不持有 MySQL 事务或 leader 行锁，只周期续短租约。
- 候选 collection 唯一且未发布；完整校验后原子切 alias。
- 旧 leader 的迟到 RPC 不得修改当前发布 collection。若外部 API 无 fencing，使用不可变物理 collection 隔离。
- 当前实现每次发布使用随机唯一候选，业务读取 SQL lease CAS 提交的物理 collection；alias 只作辅助入口，其迟到变化不得重定向业务读取。详细故障验证见 `deploy/DB_RISK_REMEDIATION.md`。
- Milvus 失败不能回退为全表 LIKE 或每进程本地全文扫描。

## 测试

至少注入：连接前失败、写后断连、响应超时、重复回执、迟到成功、取消竞态、结果回收失败、清理失败和进程重启。每种情况断言远端调用次数和本地状态，不只断言 HTTP 状态码。

生成执行器必须在素材适配策略之前处理持久账本状态：SUBMISSION_UNKNOWN、PROVIDER_CAPACITY、GENERATION_NOT_SUBMITTED 不切换档位、不换幂等键；生图和生视频共用此规则。已有 task_id 的 PROVIDER_PENDING／COLLECTION_FAILED 继续查询／回收原请求；这些状态即使缺少 task_id 也不能降级为备用路由提交。未知原请求未完成对账时，失败真机 case 不重跑。


同一图片任务内的依赖执行只服务于本次准确 SQL 授权集合。依赖解析与 generation_scope 共用，最多 100 个目标；独立图片按 GENERATION_CONCURRENCY 有界并行，子图等待父图成功及产物引用回写，返修父图等待本次新 Take。每线程仍通过原 provider 账本、租约和全局/域预算；不增加跨任务 DAG 权威。失败保留已成功兄弟、原未知请求和身份；原回执读取不受新授权或新提交容量阻塞。原片强依赖在审批和实际提交前分别校验，不以模型提示词代替门禁。
