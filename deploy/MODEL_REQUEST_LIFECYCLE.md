# 沙箱模型原请求生命周期

本批修复模型网关与沙箱运行时，不新增服务。原实现只有任务 token 预留，没有持久请求身份；响应头或 SSE 心跳可无限延长空闲超时，运行时又把未取得响应当成自动重试理由。视觉请求总时限、供应商和沙箱分配对账沿用已发布协议。

## 请求与未知结果

- SQL 在 POST 前原子写入 request_id、原 job/execution、规范请求摘要、预留预算和绝对 unconfirmed_until。上游收到 X-Client-Request-Id，响应的 request-id/x-request-id 只在安全字符和 128 字符内落库。不保存模型提示词、响应正文、能力或上游密钥。
- 一个 job 最多一个付费模型调用在途；started、unknown 或 expired_unknown 阻止同 job 的新付费调用，包括更换 payload/execution。count_tokens 无付费副作用，仍消耗原任务请求次数并经过入口和时限保护。正常 completed 后不同请求可以继续；已完成的同请求摘要拒绝重复 POST。rejected 只有明确未受理才允许再次提交。
- 连接失败发生在发送前、或上游明确 400/401/403/404/422/429 才记 rejected、退回该次 token 预留。上游 5xx、断流、总时限、进程退出都保留 started/unknown 和保守预算，不自动重放。可信终止与 usage 只结算一次；旧合法请求的预算仍属于原 job，不能因为修订变化而丢失结算。
- 当前同步 Messages/Responses 通道未配置可用的原请求状态查询契约；供应商 request-id 仅作对账证据，不能当成生成 task-id 调用查询。没有查询能力或查不到结果时采用明确期限兜底，禁止猜测 GET 地址或以重发验证是否成功。若后续接入可查询异步模型，必须新增原身份查询适配和真实查询用例。
- DeepSeek、Claude、Codex 分别配置 GATEWAY_*_UNKNOWN_RELEASE_SECONDS，默认 1800 秒。每个 Media 对账池周期最多释放一条到期记录，状态 expired_unknown、review_at/error_code 保留；软删除不影响占位或到期扫描。只释放本地集群名额，不修改远端状态、不给 token 退款、不推进父任务、不允许原 job 自动重试。迟到 usage 只补原记录，不能重新结算或重新占位。
- 异常审计使用 `scripts/observe_external_reviews.py --resource model --limit 50`，固定截止时间和稳定游标。查询不能触发重试、取消或删除记录。

## 单次模型请求超时的滚动发布

沙箱网关、导演代理、编剧和分镜的单次模型请求默认上限均为 240 秒。网关与导演代理的读取超时也为 240 秒，持续返回数据不会重置总时限。沙箱桥接默认 260 秒，覆盖网关读取请求体的 15 秒和额外 5 秒余量。沙箱 DeepSeek 客户端默认 265 秒，仍受任务剩余时间约束。视觉审片、连接超时和任务总预算独立配置。

发布前检查在途请求和清理，备份配置，校验数据库兼容与 Nginx。所有同类实例使用相同配置。先滚动 Media 使新沙箱取得外层时限，再更新导演和网关。已分配沙箱沿用原参数，原请求保留原期限和身份。核实运行值、租约和迟到回执，回滚时恢复原配置及代码并按相反顺序更新服务，不重放原任务。

## 传输与容量

| 层 | 默认边界 | 保护点 |
| --- | --- | --- |
| 网关 HTTP 入口 | 集群 32 / GATEWAY_INSTANCE_COUNT 向下取整 | Uvicorn 连接和 ASGI 鉴权/正文/SQL 前，无等待队列 |
| 付费原请求 | SQL 集群 24，包含未知结果 | 短事务全局准入锁，扩容不放大 |
| 请求正文 | 8 MiB、总时限 15 秒 | 逐块读取，超时未提交上游 |
| 上游响应 | 总墙钟 240 秒、总 16 MiB | 包含响应头、心跳正文及下游发送，断连清理仍结算原身份 |
| 沙箱桥接 | 每沙箱 4 个线程、监听队列 4、总 260 秒 | 从 HTTP 解析开始计时，到期 shutdown 原连接；不接受无界线程 |
| 未知释放 | 每个供应商默认 1800 秒 | 大于网关总时限加 12 秒结算清理窗 |

沙箱桥接在结果未知后关闭本次执行的后续模型提交；向原生 SDK 返回明确 400 和内部 model_outcome_unknown，避免 SDK 对 409/5xx 再次自动重试。运行时未知或缺失错误不重启 Harness。已确认未发送、容量不足或明确 429 可以按原预算退避。新错误向用户提供 code/phase/retryable/side_effect_state；内部原请求 ID 可用于审计。

内存峰值受入口数×正文上限、付费并发×响应上限约束；JSON 解析和复制仍有倍率，应按实际任务分布观察 RSS。计数、排队和响应字节是不同约束，不能只提高其中一个值。没有新增 API 热点查询或 Redis 键。

## SQL 审查

| 操作 | 索引和行数边界 | 锁顺序 |
| --- | --- | --- |
| 准入锁 | uk_gateway_capacity 单行 | global → 原 sandbox_agent_jobs → 原模型记录 |
| 原授权/预算 | uk_sandbox_agent_job 单行 | 与原授权撤销使用同一原任务行 |
| 原 job 阻断 | ix_gateway_job_state，LIMIT 1 | 含归档行，不能软删绕过 |
| 同摘要去重 | ix_gateway_execution_hash，LIMIT 1 | 不从外部回包猜测可重试性 |
| 全局在途 | ix_gateway_pending，LIMIT GATEWAY_INFLIGHT_LIMIT（默认 24） | 全局锁内计算，包含 started/unknown |
| 原请求完成/回执 | uk_gateway_request 单行 | job → request，结算与状态原子提交 |
| 到期释放 | ix_gateway_expiry，LIMIT 1 SKIP LOCKED | 只锁 request；不锁 job、不退预算 |
| 删除投影/审计 | ix_gateway_delete / ix_gateway_review，有界游标 | 保留原身份和未知占位 |

## 发布与恢复

停全部数据库写者，备份配置、代码和完整数据库；恢复到空隔离库验证原列摘要，再运行 `scripts/migrate_model_requests.py` 并重复验证。迁移只增加两张表，不改历史模板或业务行；重复执行逐表比较完整 DDL，发现漂移拒绝继续。新生产者、消费者、清理池一起启动，不能混用缺少账本的旧网关。

发布后先运行新增 ledger/HTTP/桥接用例，再执行授权预算、沙箱、供应商对账和普通单元回归；核对实际两个 Media 的期限一致、网关启动连接上限、部署文件哈希及全库恢复证据。按用户本次要求，线上验证通过后才提交推送，提交树必须等于冻结候选。

故障测试使用真实隔离 SQL、真实 TCP、两个独立网关进程、1000 次受控 ASGI 到达和已安装的原生 DeepSeek SDK，注入短期限/回包，不等待半小时、不消耗真实模型费用。该证据证明所列故障和局部并发边界，不是十万用户并发认证，也不代表所有外部调用已经整改完成。导演模型代理、对象存储/索引和沙箱其他 SDK 调用仍在独立审查范围。

恢复不能直接用不认识模型未知状态的旧代码重启：保留账本和审计数据，先停止写者并保持原请求阻断，再恢复已验证代码或向前修复。不把本地释放解释为远端取消或费用结清。

### 沙箱模型响应与下一轮提交顺序

同一任务收到原生终止帧即可发下一次请求。网关必须先在原 request_id 上完成本次结算事务，再发送含 message_stop 或 response.completed 的终止片段和尾部，非流式 JSON 复用原解析缓冲。前部 SSE 增量直接透传，所有片段仍共享原 16 MiB 与总时限。未读到完整终止、结算失败、客户端断开、进程退出或取消均不能用重发模型请求补偿，未决账目继续按原协议阻断。只有读完且结算成功才放行正常终止，清理只发起一次。

### 发布与验证

在独立数据库中，模拟上游在终止帧后延迟关闭 200 毫秒。读取终止帧后立即核对 completed 和实测用量，原摘要仍拒绝，下一不同请求只提交一次。覆盖 Responses 跨片、JSON、结算失败、进程退出、心跳、迟到用量、两个网关竞争和鉴权前限流。线上检查无在途任务和 started 账目，备份配置和旧版本，检查兼容与 Nginx，单独重启模型网关并核验健康及服务配置。异常时停止该进程、还原同一版本代码和版本标记并启动原进程，禁止修改原请求状态或重放。

没有新的 SQL、Redis、表结构、队列、等待重试或入口名额。SSE 终止后增加的暂存使用原响应预算，每次最多 16 MiB，按默认集群 24 个在途算，尚未结算的终止缓冲合计最多 384 MiB。计入已结算仍在发送的连接时，以入口 32 个计算为 512 MiB 正文，另计 Python、解析与网络开销。分块下发每次至多 64 KiB。这是上界估算，千请求限流测试不能替代十万用户同时到达。

## 沙箱任务预算排查

按 job_id、execution_id 关联网关日志。收到 `sandbox.model_budget_rejected` 时核对以下信息。

- `model_budget_exhausted` 表示 requests_left 耗尽，包含只计次数的请求。此时尚未检查上下文，input_estimate 和 output_floor 均为零。
- `model_context_over_budget` 表示 input_estimate 加 output_floor 超过 budget_left。输入估算取原始请求字节数整除二，输出下限取本次允许上限与 1024 中较小值。它们用于预检，结算另看原请求 usage 与缓存权重。
- 两者均在本次发送前拒绝，HTTP 429 和错误头保持原样。桥接仍按永久预算错误停止自动重试。不得据此推断历史请求均未付费、给原任务补额或替用户重提。

新建任务采用 XIAOBAI_SANDBOX_REQUEST_BUDGET=200、XIAOBAI_SANDBOX_TOKEN_BUDGET=3000000 的默认值。线上显式覆盖须同步调整。预算由导演执行提交工具时在原入队事务中写入。滚动更新所有导演实例并核对进程配置，验证新任务初值。网关仍从原任务行读余额，发布诊断时核对原在途模型请求和沙箱分配身份，验证健康、授权及终态。无需修改表结构或转换线上数据。回退恢复原代码、配置和受影响服务，既有账本在发布及回退时均不得重置。使用 `tests/check_gateway_transport.py` 在隔离 SQL 和回环 HTTP 下验证差一个单位拒绝、等额允许、次数耗尽拒绝、回执与结算。禁止在用户任务中主动制造超额。

## 沙箱模型输入预估

仅在 model-gateway 启用，不改变主导演、付费生成、模型请求身份或输出上限。默认 `XIAOBAI_GATEWAY_INPUT_CALIBRATION=shadow`，仍用原请求字节数整除 2 预留。观察 `sandbox.model_input_estimate` 和 `sandbox.model_budget_rejected`，按请求身份对照 full_input_estimate、image_adjusted_estimate、calibrated_input_estimate、logical_input_tokens、prefix_matched 和 calibration_applied。拒绝发生在上游之前，没有实际输入回执。估算差值不能算成实际费用节省。

启动全部同类实例时用相同配置。确认对应模型的完整回执、峰值低估、预算拒绝及异常率后，才将已验证的 harness/model 精确名称写入 `XIAOBAI_GATEWAY_CALIBRATED_ROUTES`（逗号分隔），并将模式改为 `apply`。无匹配仍走原预留。回退时设为 `off` 并平滑重启网关。旧请求按原 request_id 在原账本结算。无需数据库迁移或恢复缓存。

完整历史前缀、同一授权和相同选项才允许沿用基准。候选取图像调整后的全量估值与「上轮未加权输入乘 1.05 向上取整，加 512，再加全量增量」中的较小值。只对明确的内嵌图片块按 512 像素分块，每块 1024，至少 2048，且不增加旧估值。未知格式回退。实际预算仍按原有缓存折算。原生流结束后才提交结算，已完成但缺用量的预留允许原请求的可信完整回执补结算一次。过期未知请求仍只记录迟到证据，禁止重发。

## 终态与二次故障

按[网关错误矩阵](../docs/ERROR_CONTRACTS.md#沙箱模型网关)联合读取 state、error_code 和 actual_tokens，completed 仅表示原模型调用已结束。无可用用量时按原预留核查，不自动退款。清理总预算仍为 12 秒，上游与客户端各最多 1 秒，账本阶段 10 秒。无新增请求、并发池、SQL、配置或表变更。原 HTTP 入口、校准开关和全局准入保持不变。

发布前跑隔离 SQL 生命周期、双进程 HTTP、预算、校准、沙箱安全和十万到达测试。按 ix_gateway_pending 有界核查 started 和 unknown，核对媒体任务、供应商及清理，备份配置与代码，检查 Nginx，空闲时单独停止网关并再次核查。启动后验证实际进程配置、网关直连健康、入口健康和部署目录故障注入。异常时还原旧版本并重新启动网关，不改写历史账本或重发原请求。

### 响应超时与用户提示

- 网关在未完成的响应总时限或读超时时，将 model_response_timeout 写入原请求 error_code，state 保持 unknown。前置连接失败仍为 rejected。终止、结算及下发阶段的故障不得覆盖已确认的结算。对账到期保留已有 error_code，既有历史记录不补猜原因。
- 沙箱桥接报告读流中断时，中间事件只说明已知现象。统一 Media Worker 在验证最终失败回执后，仅对 model_outcome_unknown 按原 job 查询一次。取 unknown 和 expired_unknown 各一条，必须恰好一条且 execution 匹配才采纳。查询故障留脱敏诊断，主错误仍可交付。任务卡和导演接续沿用 model_outcome_unknown、model、retryable=false、side_effect_state=unknown，提示核对原请求与费用，再次提交可能重复计费。
- SQL 仅新增失败收尾的只读短事务。两次 ix_gateway_job_state 等值定位各 LIMIT 1，UNION ALL 同一往返，至多返回两组执行身份和原因码。无连表、排序、行锁或额外轮询。隔离 MySQL 同 job 5,000 条完成记录和 1 条未决，EXPLAIN ANALYZE 两支均为该索引定位，实际各取 1、0 行。到期更新仍按原 id 单行执行。无 DDL、配置、入口或 Redis 改动。并发受现有编辑执行和续办池约束，十万用户到达时未准入者不进入此查询。该局部验证不代表十万用户实测。
- 发布前检查在途任务、原未决占位、导出和清理，备份原代码和配置，检查 Nginx。同步模型网关、Media 和导演实例，核对实例配置、健康和原请求身份。恢复时同组回退，保留账本，旧版可继续识别 unknown。禁止重放或修改历史失败事件。
- 复核 check_gateway_transport.py 的慢响应头、心跳断流、双进程准入，check_gateway_lifecycle.py 的跨执行隔离、超期和迟到回执，以及 test_sandbox_failure_semantics.py 的用户提示、断流和诊断读取失败。使用环回模拟上游与隔离库，无需发起付费调用。
