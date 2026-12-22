# 按供应商和模型接入对账

同一个模型在官方、代理、不同区域和不同账号上必须独立验证。对账开关属于准确的版本化路线。审批时固化，恢复时按原路线匹配。新发资格和原订单对账资格分别管理。核对和记账必须分开，禁止查单时生成或调用创建接口。

| 原请求状态 | 能力 | 故障恢复与账务 |
| --- | --- | --- |
| 已有原任务号 | query_task | 由适配器查原任务，身份冲突保留原事实，查单超时保留已受理。 |
| 提交超时、断网、提交进程被杀且未记录回执 | lookup_submission | 只有明确支持按已持久化关联键查受理状态才能调用。缺失、未找到、多匹配或超时均不重发。 |
| 是否扣费未知、估算待确认或已出账后退款 | lookup_charge | 只接受原账户、原请求、原任务的独立凭证。读账超时不改余额。迟到收费和冲正仅追加原账，用户解冻后不追扣。 |
| 没有对应能力 | 人工核对 | 不发请求，保留待核记录。供应商只有汇总金额时独立核对账户差额，不摊到猜测的订单。 |
| 进程退出、重复领取、回滚 | 保留版本 | 自动查账复核对账围栏，人工复核验证原单签名授权。按唯一凭证幂等。旧执行不得交付、改余额或补发。 |

## 配置和接入

在 [MediaRoute](../../shared/media_routes.py) 的 reconciliation 写入 ReconciliationPolicy。`supports_task_query`、`supports_submission_lookup`、`supports_charge_lookup` 分别对应下表的三种操作，严格布尔值，缺省关闭。有任意能力开启时必须登记 evidence_id。路线绑定供应商、模型、区域、账号范围、端点、协议及版本。不同部署不能继承彼此能力。变更时发布新版本，保留旧绑定。缺少证据、未注册方法、能力关闭却有方法、重复或错绑时，RouteRegistry 拒绝启动该配置。原路线下架后保留其对账方法，不得换新配置读取旧账。

[统一接口](../../shared/media_reconciliation.py)的入口为 `await reconcile(...)`，启用的对账方法都必须是异步函数。宿主从原意图重建身份，每次只选择一种操作，在事务外传递绝对时限与原绑定传输对象。Reconciler 的各方法仅负责受控的只读请求、供应商鉴权、原身份及响应核验、标准结果和错误转换。没有相应能力返回 unsupported，未匹配返回 unconfirmed，获得受控证据返回 observed。不得因查不到就把收费记录改为零或自动生成。适配器异常必须保留原排查号，上层按原动作退避核查，不切换供应商。上层不按 provider 名称分支。

| 能力 | 适配器返回 | 宿主处理 |
| --- | --- | --- |
| query_task | 原任务 Result，可能仍在处理 | 仅更新原执行回执，后续按独立交付和结算协议继续 |
| lookup_submission | 核实后返回 Submission，绑定原路线、请求、追踪号与唯一远端任务号 | 持久化原受理事实，后续按原任务号查询 |
| lookup_charge | 对应原身份的 Bill，包括稳定凭证、charge 或 reverse、原始单位和精确金额 | 独立事务 record_bill 复核对账租约及原绑定，调用 record_cost。冲正不改变用户积分 |

现有三条视频查询通过 direct_reader 在适配层调用原协议 GET。其他两个开关均未开放。新增协议需要独立实现缺少的读取方法并提供同路线上验证过的证据。lookup_submission 目前接收可恢复的异步受理号，若同步协议可查原文件，须先增补受控文件恢复契约。只有认证的独立账单可提供实际金额，查询用量不能替代收费明细。

## 本轮逐路线核查

| 候选路线 | 有原始回执 | 无回执的追踪依据与限制 |
| --- | --- | --- |
| GPT 图片兼容网关 | 同步结果 | [官方排查说明](https://developers.openai.com/api/reference/overview/)中 X-Client-Request-Id 可交支持人员查收件情况。代理透传未证实，不能自动查账 |
| 方舟 Seedream | 同步结果 | [单次同步推理用量](https://docs.volcengine.com/docs/ark/get-inference-request-usage-api?lang=zh)需要请求编号与结束时间所在小时。当前模型和代理的可用性未证实，无编号不适用 |
| 方舟 Seedance | id 查询原任务 | [任务列表](https://console.volcengine.com/ark/region%3Acn-beijing/docs/list-video-generation-tasks-api)及[任务回调](https://console.volcengine.com/ark/region%3Acn-beijing/docs/create-video-generation-task-api)需另行验证原请求关联和身份，禁止仅按模型和时间匹配 |
| 百炼 HappyWan | [task_id 查询原任务](https://help.aliyun.com/zh/model-studio/happywan-video-generation-api-reference) | [审计日志](https://help.aliyun.com/zh/model-studio/model-log)可记录 X-DashScope-Custom-Data，但控制台不支持按该字段筛选。内部网关透传及日志投递均未验证 |
| PixVerse | video_id 查询原任务 | [追踪号](https://docs.platform.pixverse.ai/start-here-2394989m0)供排查。按[官方计费说明](https://docs.platform.pixverse.ai/billing-and-usage-2394984m0)响应 credits 只供初核，最终看账户扣款、退款明细 |

提交追踪号于意图事务持久化。GPT 图片、HappyWan、PixVerse 的直连客户端按协议携带，实际网关透传未验证，方舟两条路线暂不发送自定义头。无外部回执且缺少反查依据时，原请求留在[待核清单](direct-execution.md)。当前没有自动账单读取、总账差额导入或按时间分摊。后台[本地占位释放](../EXTERNAL_RECONCILIATION.md)不查单、不结束成本待核。

## 人工逐单核对

1. 在私有终端按[人工复核步骤](direct-bills.md)运行 `scripts/direct_bills.py` 的 `--pending` 和 `--inspect`，按原计费账户和原提交追踪号定位。已知任务号必须与上游单据一致。无任务号只允许上游正式凭证明确回显实际发送的原追踪号。不得将本地追踪号当作外部证据。
2. 独立复核人验证原始凭证真实性、关联、原计费单位和金额，为指定环境、操作员、原单及单据行限时签名。预览无写权限，签名验证不能证明原件来源。没有受信公钥或证据不完整则保留待核。
3. `--apply` 逐单锁定原请求与绑定，按凭证去重。确认总额含明确零费用时同事务退出待核。冲正使用新凭证引用原扣款，累计不超原额。退出异常或提交不明先 `--verify`。独立于用户冻结与执行租约，不重开任务、不交付、不改用户流水。

## 验证与上线限制

- [人工成本测试](../../tests/check_direct_bills.py)核对隔离库原件、签名、权限、同证并发、重复和超额冲正、迟到任务号及提交失联。签名和单据均为合成夹具，不证明真实供应商账单或生产信任配置已验证。
- [接口测试](../../tests/check_media_reconciliation.py)覆盖能力矩阵、缺失实现、错绑、已退役配置恢复、无匹配、到期、异步认领、错误凭证、过期对账围栏、模拟迟到扣费、重复扣费与冲正。可反查和可查账的正例使用隔离测试适配器。
- [故障测试](../../tests/check_direct_network.py)以真实 TLS 客户端、回环中继、独立供应商 HTTP 测试端和隔离 MySQL 复现[五种提交窗口](../DIRECT_FAULT_COVERAGE.md#五种提交窗口)。005 在发送意图提交且 TLS 握手完成后、写入首个 HTTP 字节前强杀，转发口和供应商均收不到 POST。001 至 004 的中继每次完整收到 1 个 POST。转发前断开或杀掉发送 Worker 时，供应商收到 0 个。转发后超时或杀掉 Worker 时，供应商收到 1 个。SIGKILL 仅针对测试子进程。有效租约不能接管。测试在库内提前设置两处租约到期，由新进程调用真实 media.claim 续办，原冻结截止不变。测试通过宿主调用直连步骤，未启用生产调度分派。
- 接管后 5 组的原尝试状态 attempt_state 与供应商事实 provider 均应为 unknown，未重复投递。这里仅提前设置积分截止时间，原请求占位仍有效，补记完成后两个字段均应为 completed。占位到期后原尝试固定为 expired_unknown、供应商事实可由迟到回执更新，见[独立占位测试](../../tests/check_direct_occupancy.py)。测试提前设置冻结到期，核对释放 300 积分，实扣 0。未转发分支无账单，费用保持未知。已转发分支另注入经测试端确认的受理号、完成事实和模拟 2 元账单，仅平台承担。费用数值为合成值，不能据此推断供应商价格。未验证公网网关、真实出账、生产跨机接管或十万用户并发。
