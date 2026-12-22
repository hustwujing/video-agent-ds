# 原请求对账与本地占位释放

图片与视频只走[直连执行](providers/direct-dispatch.md)。MySQL 原请求、原绑定和用户流水分别保存证据。媒体续办、后台释放本地占位、到期解冻和人工账单核对分别执行，任何一个入口都不能代替其他入口的授权。

## 协议与风险口径

| 边界 | 行为及恢复 |
| --- | --- |
| 原请求提交 | 锁内核实原任务、租约、批准条款、冻结与额度。同事务提交 provider_attempts 和 direct_execution_bindings，保留原请求键、UUID v4 提交追踪号、原账户、未确认期限和成本待核标记。仅成功新建意图的原调用者可发一次。提交回执丢失时接管者只复核原单，旧租约的 submitting 转 unknown。 |
| 原任务查询 | [适配器](providers/reconciliation.md)按原账户和原任务号异步查单。同步图片只恢复受控原结果。网络中断、无任务号、未找到、权限异常和身份冲突均不能证明未受理。无已验证的反查能力就保留未知，不猜测、不重发。 |
| 执行占位 | submitting、accepted 和 unknown 占用本地在途名额。只有原身份匹配、无错误且明确仍在处理的查询回执可刷新未确认期限。图片和视频分别按 `PROVIDER_IMAGE_UNKNOWN_RELEASE_SECONDS` 与 `PROVIDER_VIDEO_UNKNOWN_RELEASE_SECONDS` 设置，默认均为 3600 秒。 |
| 独立释放 | 达到原 unconfirmed_until 且复核通过后标记 expired_unknown，保存原期限、原状态和核查原因。后台不调用供应商。此操作仅释放本地在途名额，不证明远端已停止或取消，也不返还提交速率。远端实际并发仍可能更高。 |
| 迟到证据 | 迟到任务号、状态、诊断只按原请求和原提交身份复核留证，不重开已释放状态，不授予旧 Worker 交付或扣款权限。归档不抹除原单。 |
| 到期解冻 | [用户冻结](providers/credit-expiry.md)独立截止。未交付按原账本解冻，已交付与已解冻明细不可重开。用户解冻不提前释放本地在途名额。 |
| 成本核对 | [人工核对](providers/direct-bills.md)按原账户逐笔验证单据、签名授权和唯一关联。明确总额含零费用时才退出成本待核。估算、解冻、占位释放或拒绝均不足以结清。冲正只追加成本凭证。 |

私有运维终端执行 `PYTHONPATH=. .venv/bin/python -B scripts/observe_external_reviews.py --resource provider --limit 50` 只读浏览异常队列，最大 100 行。后续页传回原 through 及 next 的时间和主键，分别用 `--through`、`--after-time`、`--after-pk`。禁止 OFFSET、批量重发或记录公开日志。待核费用另用 `scripts/direct_bills.py --account-scope "$SCOPE" --pending`。

## SQL、资源和跨服务影响

| 路径 | 边界与索引 | 锁与影响 |
| --- | --- | --- |
| 新提交 | [原单意图](providers/direct-execution.md)按 job 和 target 去重，原请求和绑定各一行 | 先取得原业务锁及新发准入，提交后才调用远端 |
| 占位候选 | ix_provider_reconcile(state,reconcile_at,pk_id)，三种状态分别取 reconcile_at IS NULL 的一页，每组最多 32 项 | 先按主键截取，再合并取前 32 项。截止不在索引中，未到期项也推进游标 |
| 占位复核 | 最多 32 个主键，按序 FOR UPDATE SKIP LOCKED | 持锁核对直连标志、请求键、状态、无领取令牌和数据库截止时间，条件更新并核对行数。只改原请求，不锁父任务或积分账户 |
| 异常列表 | ix_provider_review(review_at,pk_id)，固定页加一条哨兵 | 只读，保留截止和键集游标 |
| 发现模型过期 | idx_discovery_expiry(state,unconfirmed_until,id)，started 和 unknown 各取 1 项 | SKIP LOCKED，按最早截止处理一条。不改父媒体或会话，不退款、不重放 |
| 迟到模型回执 | uk_discovery_request(job_id,request_key) | 只补原已过期请求 response，不恢复执行 |

[占位扫描](../shared/direct_execution.py)首个满页记录本圈主键上限。短事务提交后才推进进程游标。跳过的锁下一圈重读，重启从头开始。刷新或回执优先提交时，以锁内重读的状态和期限为准。先释放时，迟到证据只补原单。并发实例不依赖共享游标。

[Media Worker](../edit-worker/main.py)按 `CLUSTER_EXTERNAL_RECONCILE_SLOTS` 除以 `MEDIA_WORKER_COUNT` 向下取整，按 `EXTERNAL_RECONCILE_POLL_SECONDS` 调度，满额不积压排队。先做独立积分扫描，再由[外部清理](../shared/external_reconciliation.py)处理直连、沙箱模型、导演模型和发现模型。本地占位和用户解冻各自限制为每进程同时最多一页。无新增服务、Redis 键或 API 远程调用。隔离多连接故障测试不能证明十万并发容量。

## 发布与恢复

1. 按[隔离占位测试](../tests/check_direct_occupancy.py)、[中断测试](../tests/check_direct_network.py)、[超期解冻测试](../tests/check_credit_expiry.py)和[人工成本测试](../tests/check_direct_bills.py)核对截止前后、查询续期、跳锁、重启、迟到和并发结果。时间注入、合成单据和本机 TLS 不证明真实出账或线上负载。
2. 按[停写切换](providers/direct-cutover.md)核对任务、租约、未决外部请求、冻结和成本待核。发现未解决旧生成请求须停止切换。备份代码、配置和数据库，检查 Nginx，按[迁移步骤](providers/credit-migration.md)持维护屏障恢复演练并核验表和索引。
3. 同类服务统一版本和配置。核对实际对账份额、期限与原账户恢复能力。观察 `provider.reconciliation`、`provider.direct_expiry_failed`、`credit.expiry`、`credit.expiry_failed`。检查 review_at、review_reason 和原账本，不能用日志替代提交证据。
4. 故障先停新发，保留原单恢复、独立释放、解冻和账务。回退须保留原请求、已释放状态、所有新流水与原单凭证，不得恢复旧生成命令、改写未知状态或用旧快照覆盖已提交账目。

## 全外部调用后续覆盖

视觉模型补充：Responses 与 Chat 非流式原先一次 read() 可能被缓慢字节持续续期，响应头同样不能只依赖 socket 空闲超时。现在请求共用总墙钟、到期 shutdown socket、正文 read1 有界读取；保留原 request_id，上传阶段开始后异常一律按可能已发送处理，不自动重提。每个已准入视觉请求最多增加一个定时线程，退出取消并回收；API/SQL/Redis 准入路径不变。新增 4 条真实 TCP 故障 Case；原代码可复现其中 3 条期限失效，修复后全部通过。仅涉及宿主导演与 Media 子进程代码，无数据库或前端变更；发布备份代码/配置并重启对应服务，先新增 Case 再受影响视觉回归。

本文只覆盖列明的原请求和占用。沙箱分配、执行、模型网关、存储和索引调用按各自恢复协议验收。

沙箱分配与清理的未知占位、重复创建和迟到回执另见 [沙箱对账部署](SANDBOX_RECONCILIATION.md)；模型网关/执行模型、存储和索引后续覆盖仍需完成，不能据此宣称所有外部链路已经补齐。

沙箱模型账本和到期释放复用同一 Media 对账池，新增原请求审计，不新增服务。同步模型通道没有已配置的状态查询契约时执行明确的未知兜底，详见[模型生命周期](MODEL_REQUEST_LIFECYCLE.md)。

## 2026-12-15 后台查询环境修复

此标题保留供历史链接定位。原命令行查询器及其临时运行环境已退出生成链路。新版本不得安装、传入凭证、启动旧查询器或用历史验收代替直连原单核验。
