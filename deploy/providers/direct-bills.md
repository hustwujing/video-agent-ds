# 直连供应商逐笔成本复核

## 设计与恢复矩阵

本操作仅面向受信对账人员。原供应商账户的正式收费明细或书面确认、原计费单位和唯一单据行构成成本依据。复核人独立核对原件、上游关联号和金额，逐笔离线签名。项目只验证受信复核人的声明和当前原件一致性，无法鉴别供应商原件本身的真实性。未经复核的文件、用量、估价、用户消费、时间邻近和账单差额一律不能单独记账。

原业务记录仍是 MySQL 中的 direct_execution_bindings 和 provider_attempts，成本权威是 provider_cost_events。人工命令没有供应商密钥或调用权限，不启用任何新接口。自动查账仍走原[能力和领取围栏](reconciliation.md)。人工写入由指定账户范围的短期签名授权，按原请求串行，在单事务内核对并追加成本事件，与确认时移除待核标记一同提交。独立于原任务执行租约、队列、额度、交付、归档、用户账户和退款。禁止使用对账授权提交生成、重置任务、回填交付或更改用户账本。

| 故障与边界 | 证据及处理 |
| --- | --- |
| 供应商上报用量、价格、点数或零值 | 仅在核验原任务身份后随回执事务记录，查单单列 provider_reported。没有正式凭证仍待核，禁止改变用户账本或用量换算 |
| 多次轮询、重复回执、迟到回执、交付回滚 | 同阶段保留首份和最近非空快照、真实请求操作及数据库观测时间。内容相同不刷新时间，不做加法。终态后迟到的处理中回执不能替换终态。提交前退出不补造回执，原任务仍只查原号 |
| 原号不符、错误信封、畸形金额、单位无效、夹带私密字段 | 不采信冲突回执。白名单外信息不落入上报记录。查询再次过滤，账单签核仍只绑定原身份。诊断空间不足时优先保留原执行事实，不能把成功变成失败 |
| 无明细、总账差异、无准确关联、未证实零费用 | 保留原账户和原币种待核。不凭时间、模型、任务状态或同金额猜测，不把未确认写成零 |
| 原始交易已有关联任务号 | 复核人必须在原账户凭证中确认同一任务号、区域和账号。提交追踪号不能替代已知任务号 |
| 没有外部任务号 | 只允许传输协议确实携带平台追踪号且上游在正式明细或书面确认中明确回显同一 UUID 时逐笔核对。未证实透传不得签名 |
| 租约到期、已归档、未交付、用户已退款、迟到收费 | 继续查原绑定。真实费用只影响原供应商成本，不重开任务、不改代付责任、不追扣用户 |
| 文件替换、复核权限过期或撤销、签名或环境不符 | 拒绝操作。保留原单和证明重新核查，不改库内待核状态 |
| 乱序冲正、单位冲突、超过原扣款、跨单复用、同证改额 | 整单回滚。冲正必须明确引用同一账户和原请求的确认扣款凭证，按正数逐笔追加 |
| 两个实例同时处理、自动查询并发、迟到任务号 | 以原请求锁、原绑定和唯一凭证为准。相同凭证重放无新增。绑定变化拒绝旧授权 |
| 锁超时、网络断开、进程退出、提交不明 | 不自动重试。先按原文件和单据只读核验，已存在返回原事实。未入账且授权仍有效才允许原样重入 |
| 回滚代码、服务重启 | 移除运维入口不删除凭证。按原账户从首屏复查，不能靠日志恢复成本或把命令退出当作入账证明 |

## ai-tool 的参考范围

逐条对照 ai-tool 提交 a4a004cba6。下表的模型、协议和业务路径分别相对 common、common/generation/providers 和 backend/app/domains/generation_platform/application。这里记录了源码默认派发，实际流量还受部署和选路影响。

| 本项目路线 | ai-tool 模型与派发 | 提交与查询，原字段和差异 |
|---|---|---|
| openai-image | image/models.py 410，image_generation.py 1752–1787 | image/openai_image.py 183–192、315–349、352–427。同步生成和编辑直接返回图片，input_tokens 和 output_tokens 在 ai-tool 分别映射到 prompt_tokens 和 completion_tokens。这里保留原名和嵌套明细，不造任务号 |
| ark-image | image/models.py 244，image_generation.py 1372–1420 | image/ark.py 148–162、389–410、495–504。同步返回图片地址。可有 prompt_tokens 及其 image_tokens 明细，completion_tokens 可回落到 output_tokens。本项目分开保留实际出现的键和图片数 |
| ark-video | video/models.py 272，video_generation.py 2672–2722、2828–2869 | video/ark.py 338–362、377–445、1086–1117。创建取 id，原号成功查询取 content.video_url 和用量。可有 tool_usage.web_search。仅观测实测 2.0 组合，顶层 duration 属于结果规格。ai-tool 另读请求头追踪号，本项目不将其当成可查任务号 |
| happywan | video/models.py 731，video_generation.py 3465–3532 | video/wan.py 322–379、575。提交读 output.task_id，查询看 output.task_status，成功用 usage.output_video_duration 返回视频时长。本项目还保留总秒数、输入秒数和规格，失败记录原错误 |
| pixverse-v7 | video/models.py 219–238，video_generation.py 3204–3215 仅覆盖 V6 Max | video/pixverse.py 22–24、60–103、136–138。V6 Max 提交读 Resp.video_id，成功才提取 credits。V7 只有本项目 PVT1 探测证明提交和查询均上报，按 Resp.id 核对查询，不以 V6 Max 证明 V7 参数或结算 |

ai-tool 远端执行通过 genmedia/provider_runtime.py 275–353 上报，backend/app/domains/generation_platform/infrastructure/persistence/task_repository.py 1032–1073 持久化执行状态和供应商任务号。video_generation.py 4004–4069 将用户积分结算结果写入日志 credits_cost，单独上报 token。image_generation.py 2114–2133 汇总图片调用用量。backend/app/models/usage_record.py 与 credit_transaction.py 记录用户用量、费率和余额变化。在上述路径未发现供应商扣款与冲正账本。新增 Ark 明细路径来自源码，解析用合成样本覆盖，未在本批实测中确认。

## 原请求与账本的物理设计

| MySQL 表 | 每行的含义和关联键 | 写入内容与查询边界 |
|---|---|---|
| [provider_attempts](../../shared/schema.sql) | 一次发送意图，主键 pk_id，唯一键 job_id、request_key | 发送前记录，受理后绑定 task_id。state 管理原执行状态，占位释放后迟到事实放在 receipt.late_reconciliation |
| [direct_execution_bindings](../../shared/direct_execution_schema.sql) | 一个目标，唯一键 job_id、target。attempt_id、credit_item_id、submission_trace 各自唯一 | binding 固化报价与路线。diagnostics 是 JSON，provider_reported 下最多六个阶段，合计受 64 KiB 诊断预算约束。result_ref、delivery_digest、delivery_evidence 记录交付。按 account_scope、cost_pending、id 分页查待核 |
| [provider_cost_events](../../shared/provider_cost_schema.sql) | 一份成本凭证，唯一键 attempt_id、revision 及 account_scope、evidence | kind 为 estimate、charge 或 reverse。unit 使用原单位，amount、confirmed、reversed_amount 为 DECIMAL(18,6)。只追加，按原请求倒序取一个最新版本 |
| [credit_order_items 和 credit_transactions](../../shared/credit_schema.sql) | 用户订单明细由 owner_id、order_key、target 唯一确定。执行绑定的 credit_item_id 指向明细 id | 冻结额 amount_units、核销 settled_units、解冻 released_units、退款 refunded_units 均为万分之一积分。用户余额变化写积分流水。核对供应商账单不触发这些字段变化 |

本项目自行增加按阶段保留供应商上报字段及按账单凭证登记成本的逻辑。用 [attempt_id](../../shared/direct_execution_schema.sql) 将原请求与[成本事件](../../shared/provider_cost_schema.sql)关联。每个原请求限同一计费账户与单位，可有一次估算、一次确认总额和多次部分冲正。凭证按账户和 evidence 去重，revision 记录追加次序。取最新行的 confirmed 减 reversed_amount 得净额，尚无 confirmed 时未知。ctime 是平台入账时间。账单分多个单位或分多笔扣款且无可核实的同单位总额时保持待核，不能把第一笔当作总额。

## 供应商返回了什么，什么时候返回

`--inspect` 在原单 `original`、执行情况 `execution`、成本账本 `cost` 之外单列 `provider_reported`。按原请求读取 MySQL 中 `direct_execution_bindings.diagnostics.provider_reported`，沿用原事务、原身份核对和行锁。该信息限对账人员查看，不发给用户，不放进复核签名或交付物。缺少上报信息时返回空对象，实际费用仍查 `cost`。

每个非空阶段保留一至两份快照。阶段为受理 accepted、处理中 pending、生成成功 succeeded、已完成但结果校验异常 completed、失败 failed 或取消 cancelled。`source` 按实际请求标明提交 submit 或原号查询 query。`observed_at_us` 是平台在原回执事务中读取的数据库 Unix 微秒时间，不能据此判断供应商计费或结算时刻。相同来源与内容连续出现保留首见时间，空回执不覆盖。发生变化时，first 保留初次观测，外层保留最近一次非空观测。两者各有独立时间和字段，禁止跨回执拼接价格与单位。中间变更不保留，先后按数据库处理顺序，无法证明供应商内部次序。

`fields` 使用原始字段路径、数值和单位，不推定单价、货币、换算关系或实扣。每份快照最多 64 项，仅接收白名单标量。小数保留原十进制文本，避免浮点舍入。计量以外的 `price`、`unit_price`、`total_price`、`cost`、`total_cost`、`fee`、`amount` 和币种、单位字段仅通过合成回执验证解析，现有实测没有单独金额凭证。未知字段、私密文本、链接和非法数值不录入。不得将整份供应商返回值写入诊断或日志。

以下是本批授权探测样本的观测，具体返回轮次不保证固定。

| 路线与样本 | 首见时机与原字段 |
| --- | --- |
| GPT Image 2，G1 五例 | 成功提交时返回 `usage.input_tokens`、`usage.output_tokens`、`usage.total_tokens`，保留实际返回的图像、文本及推理 token 明细，如 `usage.input_tokens_details.image_tokens` |
| Ark 图像，A1 三例 | 成功提交时返回输出和总 token、`usage.input_images`、`usage.generated_images` |
| Ark 视频，A2-T1 | 第 30 次原号查询成功时首次返回 `duration=4` 秒与 `usage.completion_tokens=40594`、`usage.total_tokens=40594`。两项 token 不相加 |
| HappyWan，H1-T1 | 第 14 次原号查询成功时首次返回 `usage.duration=2` 秒、输入 0 秒、输出 2 秒、帧率、数量和 SR。[参考视频样本](happywan-reference-probe.md)的总秒数 4 已包含输入和输出各 2 秒 |
| [PixVerse PVT1](pixverse-v7.md) | 探测记录中提交、四次处理中查询和一次成功查询均为 `Resp.credits=24`。查单可在三个阶段看到同一条 24 点观测，禁止按次数求和或映射为用户积分。无原始信封可供离线重放，此协议使用合成夹具验证 |

## 启用和权限

- [运维命令](../../scripts/direct_bills.py)按一次启动处理一页或一笔，独立于 API、Agent、导演、媒体执行和定时清理。要求共享数据库环境明确设置 XIAOBAI_DB_NAME，使用已有维护屏障和连接超时。操作员凭据仅授予必要的对账权限，禁止授予管理权限。只读身份需要读取维护屏障、原请求、直连绑定和成本流水。写身份另需追加成本流水和更新绑定的 cost_pending。账户范围是原路线稳定、区分大小写的唯一计费身份，禁止跨供应商或区域复用。
- 依赖来自项目既有 `PyMySQL[rsa]` 安装的 cryptography，隔离验证版本 51.0.1，使用其标准 Ed25519 验签。没有供应商验签密钥或查账凭证。禁止将复核私钥放到服务主机，或把预览结果自动送去签名。脚本依赖受控运维身份和独立审批，actor 是复核人认可的操作员标识，不能替代系统登录审计。
- 部署管理员单独维护固定的 `.data/config/direct-bill-reviewers.json`，相对已部署脚本的项目根目录。上级路径和代码应受保护，禁止操作员、Worker、Agent 和沙箱写入信任配置。按服务运行身份只读分发。信任文件及原件、签名仅放数据盘，文件属运行身份或 root，权限 0600 或 0400，私有资料目录 0700。限制路径替换、符号链接、硬链接和非普通文件。没有匹配公钥、匹配重复、配置失效或签名错误均拒绝写入，仍可只读查询。撤权先停止新对账操作并核对正在执行的单笔事务，再原子替换本地信任文件。验签在事务外完成，已开始的操作不会重读本地文件。
- 信任文件是至多 16 KiB、1–64 行策略的 JSON 数组。每个对象严格包括 reviewer、provider、region、account_scope、public_key。前四项只允许精确匹配，最后一项为原始 Ed25519 公钥的 64 位小写十六进制表示。禁止命令行传入公钥或信任路径。原始账单、声明、签名、批准单、部署版本和输出由独立审批系统按账户及凭证号归档。库内沿用原单据唯一键，不保存原件、私钥、复核人身份或签名。新代码按[部署清单](../../docs/checklists/deployment.md)发布，确认表与唯一索引已安装，首次部署仅核对帮助和经批准的私有只读结果，不发起写入。

## 操作流程

只在私有操作终端执行。下列变量由运维审批流程提供，禁止将账户、原任务标识和明细输出到公开日志。

```bash
umask 077
.venv/bin/python -B scripts/direct_bills.py --account-scope "$SCOPE" --pending --limit 50 --after 0
.venv/bin/python -B scripts/direct_bills.py --account-scope "$SCOPE" --inspect "$TRACE"
```

1. 待核按绑定主键递增，含已归档项和估算。页面 1–100 行，按 next_after 继续，满页可能再取一个空页。每轮从零开始，避免漏过并发提交。已确认后仍可按原 UUID 复核冲正。
   inspect 的 execution 与 original、cost 并列。attempt_state 是原请求行的状态。expired_unknown 表示本地占位已到期，late_state 只显示该占位到期后已记录的最新供应商状态，空值表示没有这类记录。delivery_recorded 只按原绑定的交付摘要判断，不根据远端成功或结果地址推断。结果不自洽时返回 binding_conflict，请保留原单核查。

   例如 attempt_state 为 expired_unknown、late_state 为 completed、delivery_recorded 为 false，表示占位到期后补记供应商成功，平台没有交付记录。cost.state 仍为 unknown 时没有实际费用结论，查单不会向供应商发送请求。确认收费后复查 cost，用户是否已解冻及承担方另查[积分订单](credit-views.md)。积分解冻和本地占位到期是两套时钟，先解冻、后收到回执也可能直接看到 attempt_state 为 completed。

2. 用 inspect 返回的 original 整体作为声明的 original，包括原单、请求、供应商、区域、账户、路线版本、原任务号、追踪号以及绑定摘要。摘要覆盖原审批、报价、完整路线、用户与对话绑定、目标、原请求主键和冻结项主键。仅输出必要关联字段，不输出凭证、用户 ID、输入正文、参考图或内部错误。required_external_match 是需要在供应商原件中独立核实的字段。空值须暂停。无任务号时仅 openai_image、happywan_video、pixverse_video 的客户端具备发送 UUID 的路径，仍须检查代理及原始账单确实回显，不能从本地清单复制 UUID 当作外部证据。
3. 受信人员从原计费账户取得原件，按实际行填入 statement，document_sha256 是完整私有文件的 SHA-256，原件须非空且不超过 16 MiB。下例只展示待补齐的字段，使用占位值无法入账。有效时间为 UTC Unix 整数秒，左闭右开，最长一小时。actor 与 reviewer 不同。每个凭证行在计费账户下唯一且稳定，禁止临时生成或按入账尝试改变。金额是原单位的非负十进制字符串，整数最多 12 位，小数最多 6 位。charge 为整笔确认总额，明确为零也需证据。reverse 为本次正数冲正金额，必须使用新的 evidence 且 charge_evidence 指向原 charge 凭证行。不同单位不换算，无法分单保留待核。

```json
{
  "actor": "operator.example",
  "reviewer": "reviewer.example",
  "ticket": "approval.example",
  "valid_from": 0,
  "valid_until": 0,
  "original": {},
  "statement": {
    "provider": "example",
    "region": "east",
    "account_scope": "example.account",
    "match": "task_id",
    "match_id": "original-task-id",
    "document_sha256": "<原件摘要>",
    "evidence": "invoice.line.1",
    "kind": "charge",
    "charge_evidence": null,
    "unit": "CNY",
    "amount": "1.250000"
  }
}
```

4. 运行只读预览。复核人须通过受控独立环境再次核对原件、原始身份、批准单、目标数据库与摘要。摘要使用 db.fingerprint 对 `["direct-bill/v1", [数据库主机, 端口字符串, 库名], 完整声明]` 计算，标准化 JSON 键序。复核人只在独立签名环境对 ASCII 字节串 `direct-bill/v1:<64位小写摘要>` 做 Ed25519 签名，无换行。签名文件为 64 字节原始二进制。签名授权仅限这一个账户、环境、原单和凭证行。
5. 将复核系统确认的摘要和签名用于单笔 apply。成功提交后另起只读快照复查。posted 表示本次新增，recorded 表示原请求的凭证号、操作、单位和金额已在账本匹配。预览和 verify 不校验复核人签名，允许在授权过期后独立查询历史记录。reviewer_signature_checked 仅表示本次应用验证了运维签名。核对账本不能证明该历史行最初由哪一份签名或外部原件授权，须按唯一凭证号回查独立审批档案。
6. 若退出非零、进程中断或响应不明，先按原声明和原件运行 verify。缺失、冲突、身份变化和无法连接须区分处理。旧授权不能覆盖迟到绑定的任务号。原追踪号先入账后才收到任务号时，只读核查仍可匹配同一原凭证。

```bash
.venv/bin/python -B scripts/direct_bills.py --account-scope "$SCOPE" --document "$SOURCE" < "$REVIEW"
.venv/bin/python -B scripts/direct_bills.py --account-scope "$SCOPE" --document "$SOURCE" --apply "$APPROVED" --signature "$SIG" < "$REVIEW"
.venv/bin/python -B scripts/direct_bills.py --account-scope "$SCOPE" --document "$SOURCE" --verify < "$REVIEW"
```

## SQL 与验收

[共享核对逻辑](../../shared/direct_bills.py)没有 DDL、用户表读写、Redis、网络查账、后台轮询或新增的常驻资源。沿用原连接预算，每个运维进程同一时刻最多 1 条连接，逐单运行。查询设置 3000 毫秒执行上限，元数据锁和写入行锁各等待至多 3 秒。只读请求使用独立 REPEATABLE READ、READ ONLY 快照。下表计数不含会话 SET、维护屏障和事务控制语句。

| 入口 | 查询形状、边界和复核 |
| --- | --- |
| pending | 复用原 [pending_costs](../../shared/direct_execution.py) 的 ix_direct_pending_cost，1 条 SQL，按账户和待核标记限量主键续页 |
| inspect | uk_direct_trace 点读原绑定，binding 限 16 KiB。补读交付摘要是否存在。diagnostics 仅在 JSON_STORAGE_SIZE 不超过 64 KiB 时投影固定上报节点及原整数计量，读取后再次验证字段、来源和时间。按主键读原尝试，核对直连标记及远端身份摘要，提取至多 16 字符的迟到状态并校验枚举。uk_cost_attempt 按版本倒序读 1 条。共 3 条 |
| preview 与 verify | inspect 的三条查询加 uk_cost_evidence 按账户与 1–2 个精确凭证键批读，至多 2 行。无跨表 JOIN、用户表回源、全表排序或逐行放大 |
| apply | 先按 uk_provider_request 加锁，再按 uk_direct_trace 锁绑定，读最新版本与原始收费凭证。同事务复用 [record_cost](../../shared/direct_execution.py) 最多 7 条复核与写入语句，原接口再次检查绑定及成本唯一键，确认和退出待核标志原子提交。写前与写后各 1 次数据库时钟及库名核对，失效即回滚。单笔写事务最多 13 条，提交后另行 4 条只读核查 |

在项目隔离测试环境执行 `PYTHONPATH=.:tests:edit-worker .venv/bin/python -B tests/check_direct_bills.py`。测试只创建和销毁随机本机 MySQL 库。签名私钥每次内存生成，原件、脱敏标识和信任表均为合成夹具。[14 组专项用例](../../tests/check_direct_bills.py)验证真实 db.tx、权限与过期、原件和签名篡改、追踪号与迟到任务号、不可关联拒绝、归档后确认零费用、超额和重复冲正、四连接抢同证、提交回执丢失以及写后授权失效整体回滚。新增覆盖占位到期后迟到成功、查询中途另一连接提交回执、原账实扣后余额不变、生成与交付先后提交，以及异常回执拒绝。另验证重复查询、价格变化、跨币种隔离、超限诊断和原始用量快照。单笔 inspect 仍为 3 条只读查询，首次收费写事务计数为 13 条。两条原身份加锁查询及四条只读复核 SQL 的 EXPLAIN ANALYZE 无表扫描和排序。原对账、直连执行、积分账本回归分别通过 4、16、14 项。用授权私有样本离线运行 [适配器回放](../../tests/check_direct_media_adapter_replay.py) 覆盖 15 次提交和 45 次原号查询，[执行回放](../../tests/check_direct_generation.py) 对 10 个成功样本逐笔验证查单来源、时机、计量及成本待核。未连接真实供应商，未部署信任密钥，未验证生产权限、真实账单真实性或十万并发。
