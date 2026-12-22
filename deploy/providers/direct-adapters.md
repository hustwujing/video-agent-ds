# 媒体直连协议适配器

2026-12-22，协议回放基线 `d7a1ba7`。[协议代码](../../shared/direct_media.py)与[单次 HTTPS 传输](../../shared/direct_media_http.py)现由[统一媒体 Worker](direct-worker.md)调用。五条候选均未开放生产报价。导入模块不发送请求，离线验证无需生产凭据或付费创建。

## 调用约束

服务端按[准入与恢复规范](../../docs/standards/13-media-providers.md)核验当前用户、角色、路线、报价、审批与素材。按[路线契约](../../shared/media_routes.py)取得不可变 `MediaRoute`，用同一业务项的 `Scope` 构造 `DirectMediaAdapter(route, scope)`。逻辑请求号须唯一并绑定用户，禁止用供应商任务号代替。端点、账户、区域、协议及模型版本由受信注册表提供。此层不签发授权。

| 路线 | 协议 v1 | 提交与回执 | 查询身份 |
| --- | --- | --- | --- |
| [openai-image](openai-image.md) | openai_image | 文生图 JSON 或编辑 multipart，low 单张 PNG，校验 base64、文件头与请求尺寸 | 同步，无查询 |
| [ark-image](ark.md) | ark_image | 文生图或单张 PNG data URL 编辑，单张 JPEG，核对尺寸与 HTTPS 定位符 | 同步，无查询 |
| [ark-video](ark.md) | ark_video | 4 秒，以原私有部署号提交，若返回模型名则另核对底模 | 原 `id` |
| [happywan](happywan.md) | happywan_video | 2 秒，开启异步请求头，核验 `output.task_status=PENDING` | 原 `output.task_id` |
| [pixverse-v7](pixverse-v7.md) | pixverse_video | 3 秒，`ErrCode=0` 且 `Resp.video_id` 为正整数。每次请求的跟踪号不提供幂等保证 | `Resp.id` 等于原视频编号 |

- `prepare(MediaIntent(...))` 仅编译请求。按[能力表](media-capabilities.md)匹配同一成功样本，禁止混配、切模和静默降级。模式、提示词、分辨率、画幅必填。视频另需明确时长和声音，限 480p、16:9 的静音文生或[实测参考模式](direct-video.md)。参考模式由宿主传入按画面、可选声音排列的 clips，随同一个 POST 内联。图片编辑限单张 1024×1024 PNG。1,316,572 字节的参考图限制和 1 至 4096 字符的提示词限制是本地保护，供应商最大值仍待测。文件头检查不能代替上游归属核验和完整解码。
- 经准入、冻结、持久化提交意图和租约校验后，宿主才可执行一次 `await submit(intent, transport)`。原路线的每次查询通过 `await query(accepted, transport, prompt=original_prompt)` 单独调度。原提示词仅用于诊断脱敏，GET 不携带。取消、上传、自动重试及新建替代任务均未开放。
- `HTTPS(route, root, secret, deadline, submission_trace=None, gateway_ipv4=None)` 由宿主按原绑定注入。仅走 443，不跟随重定向、不使用环境代理。每次至多一个连接，图片与视频响应分别限 24,000,000 和 1,000,000 字节。仅在[受控网关](direct-runtime.md)绑定下允许指定内网地址，全部 DNS 结果必须精确匹配，TLS 仍校验原域名。其余端点和产物下载仅允许公网。[解析和连接](async-execution.md#直连并发预算)各自有界，系统解析超时后仍占用名额直到实际退出。

## 提交追踪号

宿主可按单次 POST 生成独立的 `submission_trace`，格式限定为带连字符的 36 字符小写 UUID v4，含标准变体位。禁止复用历史追踪号，禁止写入用户、订单、提示词或凭证。格式不合法在联网前拒绝。仅用于私有日志关联及向供应商排查。追踪号不能证明受理、幂等、拒绝、扣费或退款，禁止据此重提任务或替代原任务身份。

| 路线 | 创建请求 | 查询请求 | 规范及验收缺口 |
| --- | --- | --- | --- |
| pixverse-v7 | `Ai-trace-id` 使用宿主传入值，省略则自动生成 | 每次 GET 单独生成 UUID v4 | [PixVerse 请求头说明](https://docs.platform.pixverse.ai/start-here-2394989m0)要求逐请求唯一 |
| happywan | 仅传入时设置 `X-DashScope-Custom-Data`，保留原异步请求头 | 不传 | [百炼审计日志说明](https://help.aliyun.com/zh/model-studio/model-log)介绍原生接口日志关联，仍需按供应商 Request ID 查记录 |
| openai-image | 仅传入时设置 `X-Client-Request-Id`，覆盖文生图和编辑 | 无 | [OpenAI 请求排查说明](https://developers.openai.com/api/reference/overview/)适用于受支持的端点，图片网关需单独验证 |
| ark-image、ark-video | 暂不传 | 不传 | 尚无本路线支持提交追踪头的证据 |

本地替身只验证出站请求头、错误输入拒绝、查询换号和回执语义。未实测网关透传、供应商审计写入或客服可查性。即使提供追踪号，提交响应未知时仍须按原请求核查。

## 回执与恢复矩阵

`Result` 表达单次交换证据。宿主按原用户、业务项、版本、尝试、请求号和租约原子登记。不得凭单次回执直接操作积分。

| 状态或故障 | 证据与允许的后续动作 |
| --- | --- |
| 校验失败、提交前失租 | 停止发送。核查原意图和冻结，禁止旧实例覆盖新状态 |
| rejected | 仅承认已登记的协议、HTTP 状态及错误体组合。确证未受理后按原项解冻 |
| unknown、提交断网、上线中断、回执未落库 | 停止创建并对账。候选任务号仅供核查。告知用户正在确认及冻结期限，超限按平台兜底规则处理 |
| accepted、pending | 保存原绑定。按受限队列延迟查询原任务。查询超时、身份冲突、未知状态保留受理事实并带诊断，转核查。禁止按终败处理 |
| failed、cancelled | 仅采信原任务明确终态。核查取消竞争及交付事实，未交付由平台承担。无主动取消证据时告知用户无法取消，继续跟踪，成功交付仍由用户承担 |
| completed | 上游报告完成但产物规格或定位符异常。只恢复原结果、重新收集或人工核查 |
| succeeded | 仅收到候选字节或定位符。校验下载地址、完整解码、规格、音轨、摘要和归属，归档并持久交付后才能幂等核销 |
| 重复或迟到回执、回滚、下架 | 按原绑定与账本幂等键对账。阻断新提交，保留原协议版本、账户和收集路径。禁止旧结果覆盖新交付或重复扣款 |

`usage` 只记录有界用量，禁止直接折算用户积分。宿主须在受限存储保存回执证据和[异常记录](../../shared/media_errors.py)，日志仅按白名单记录阶段、耗时、状态、排查编号及安全原码。对外仅使用 `incident.public()` 及宿主审核的进度和积分状态。禁止直接展示请求、结果、签名地址、原报文或私有记录。

## 验证与发布门槛

在仓库根目录使用项目虚拟环境执行以下离线验证。第二条仅在受控回执目录可用时执行。

```sh
python3 -m unittest discover -s tests -p 'test_direct_media_adapters.py'
python3 -I -B tests/check_direct_media_adapter_replay.py --evidence-root "$PRIVATE_PROBE_DIR"
```

[本地替身](../../tests/test_direct_media_adapters.py)检查 11 组请求、身份冲突、终态、超时、单次发送、原码与隐私边界。[回放脚本](../../tests/check_direct_media_adapter_replay.py)离线通过 15 份提交回执及 45 份查询回执，按已存证据补入 HTTP 状态。负例仅回放响应。PVT1 缺原始报文，仅验证本地替身。上述验证未发起真实调用。

生产开放前逐路线补齐[接入清单](../../docs/checklists/provider-integration.md)。已有[运行资源](direct-runtime.md)、[单图](direct-reference.md)和[计划交付](direct-publication.md)各自的隔离证据。仍需按实际价格和部署核验账户绑定、授权、全过程日志、接管、迟到回执和成本。按十万用户同时到达的目标验证分批准入、连接与内存峰值、队列和重试预算。尚未完成该并发验证。

### 供应商错误码与请求脱敏

仅精确匹配对应协议已知常量的机器码可直接分类，短提示词出现在该常量中时仍需保留准确分类。未知码、扩展后缀和全部自由文本沿用敏感内容过滤，过滤后的码不得驱动审核判定。仅确证的拒绝或失败可以登记审核拒绝，发送结果未知仍按原单处理。
