# Legacy 付费真机入口的原身份与资源边界

直连版验收沿用 12 个业务 selector。更新范围为验收脚本和离线单测，产品价格、审批、供应商、取消与恢复协议不变。原 45 秒任务只允许核查既有身份和证据，禁止由这些入口重新生成。规范依据为[外部副作用](../docs/standards/05-external-effects.md)、[数据库清单](../docs/checklists/database-change.md)与[测试发布](../docs/standards/12-testing-release.md)。

## 直连执行与能力边界

- 仅用当前直连目录中的 ark-video / sed2、已验证报价与原确认。重复确认、受理后取消、受理后重启和改变主意四项使用 free_create 单镜、480p、16:9、4 秒静音。按 [ai-tool 价格快照](providers/ai-tool-prices.md)每单预计 200 积分，前三项各一单，改变主意两单。每项单独传入累计上限 1000，任何实际报价超出剩余预算即停止。每个自有测试账号只按本单真实报价发放一次积分。
- 受理后取消必须先记录已受理的原 request_key 和 task_id，持久记录意图再执行一次 media.cancel。当前路线不支持撤单，必须收到“无法取消”提示、确认原任务 completed、所有目标已交付、未发生解冻或退款。改变主意仅在原单验证并清理完成后用不同提示词另建订单，两个结果同时核验。重复确认使用同一 approval 回读同一 job。重启前后须观察同一尚未结束的受理凭证。
- 原手势竖屏、海水过滤器单人及双人对白、双人舞三镜批量及顺序生成、上传 MP4 原片加 PNG 角色图等专属目标均单独预检。手势变体 gesture_7s 的原 shot_01 为 5 秒。直连未开放对应参数或不允许原角色、对白、双视觉输入绑定时，私有报告保存 status=not_run、passed=false、blocker 与未付费证据，进程非零退出。禁止降级为通用文生视频计入通过。V3 模板用 --case 单独选择，独立旧素材入口同样须核对原片绑定。
- 过程证据按 job、request_key 核对 media.direct.observed 中一次提交、原受理和查询直至完成，以及唯一 media.direct.finishing。实际工具调用还须核对重复确认或取消动作。仅有最终状态不算通过。

## 执行边界

`run_real_paid_matrix.py`、`run_real_material_shoot.py`、`run_real_v3_template_shoots.py`、`run_real_upload_reshoot.py` 均接受 `--total-timeout 1..86400`。该期限覆盖整次编译、报价、提交、等待、下载、核验及清理，不能每个 fixture 重置。原 `--timeout 1..2400` 仍是单任务等待期限，不缩减原业务步骤。缺省总期限按完整步骤累计：模板两项为 `2*(timeout+1200)`，三任务顺序用例为 `3*(timeout+1200)`，改变生成想法为 `2*(timeout+1200)`，批量/重启为 `timeout+2400`，其他单项为 `timeout+1800`；matrix 多选时求和。

总期限配置先落私有 journal，再进入 fixture。Linux 主线程 SIGALRM 抛出专用 `BaseException`，避免被 SDK 的普通 `Exception` 重试捕获；原外层更早期限不会被延长。超时先设置 `blocked`，原异常经入口持久化。提交中超时保留原 submit intent；清理中超时也不得再次删除、另建 fixture 或继续后续阶段。既有数据库事务会回滚 `BaseException`，未知已提交结果仍必须按原身份核对，不能把本地回滚推定为远端未受理。总期限不是新的外部计费上限，也不代替产品后台清理/原请求对账。

累计 `--max-credits` 仍必填、不可自动增加。真实原计划 quote 必须在审批/submit 前落盘并小于剩余额度；失败、取消、未知、落盘失败均不能自动退还后续可用额度。沙箱模型/租赁使用原产品请求数、token、执行时限和并发上限，独立记录；沙箱用例的 `--max-credits 1` 只是无生成任务的 CLI 正整数占位，不能解释为模型/租赁费用报价。

## 原产物与沙箱身份

公共 `wait_job` 保持原终态与3秒轮询，准确 `uk_media_id`/LIMIT1，SQL 投影限制 result 256 KiB。缺失、归档、字节哨兵异常均在 JSON 解码前停止，保留原任务不重放；生成域入口也导入此等待器，需联跑原 generation budget 普通回归。

- 原订单通过审批消费记录、任务、供应商请求、交付绑定、核销明细分别按有界键读取。当前入口每个订单最多 3 项，各明细 LIMIT 4。按 direct_takes.asset_id 批读准确资产，object_ref 在 SQL 层限 16 KiB。每单校验工作区当前 Take、附件、供应商任务和 BOSS 对象 SHA256。按自有账号 idx_credit_history 读取最多 6 条流水，超过一笔发放、一笔冻结和逐目标核销即失败。逐项核对订单、金额、版本与余额。
- 单视频必须有合法正整数 size、SHA256，最多 256 MiB；整次累计下载最多 32 个/1 GiB，下载前持久预留，不因失败释放。复用原对象的 range/etag 接口顺序读取，单块最多 16 MiB（产品配置允许的最大值），不用 managed download 的并行线程；每次写盘前检查剩余字节，最终长度/hash 必须准确一致。原 ffprobe 的可解码、帧数、时长、横竖屏断言保留，新增 bytes/hash 证据。
- 精确素材包检查先按原 media task 的唯一索引读取最多 65 条引用，含归档记录作数量哨兵；不跨业务表 JOIN。最多 64 个去重 item_id 合并一个主键 IN 查询/LIMIT65，内存映射，缺失/重复身份拒绝，再按原 `is_deleted=0` 规则保留 packages 证据。不是逐素材 N+1。
- 原 sandbox job 的 allocation 以 `(job_id,attempt_no)` 索引最多 65 条读取，含归档；超过 64 条失败。清理要求原分配全部 `retired`，`expired_unknown` 不能冒充远端已销毁；不再用 COUNT 隐藏数量边界。
- 改变剪辑想法先持久化原 owner/cid/seed turn/lease、唯一新 turn、原 job 和 instruction hash。随后同事务按父租约 fence → 原 completed seed turn/owner/cancel-null 校验 → 插入新 turn → 原 sandbox update → 新 turn 精确完成 CAS 执行。父取消、失租、错 owner、原 turn 非 completed、job 已关闭或取消均不允许继续；update 拒绝/完成 CAS 失败会回滚新 turn 和修订。`cancel_requested` 为 DATETIME NULL，使用 `IS NULL`，不按布尔 0 判断。没有续租或恢复原执行权限。

## 待执行参数

使用统一 runner 及部署真实配置，显式设置 `XIAOBAI_RUN_PAID_MATERIAL_SHOOT=1`。每个 selector 必须使用 DATA 中全新 0700 私有目录，禁止覆盖旧报告或对未知提交重跑。下表是单项可用上限，另受整轮授权预算约束。受能力限制的用例不发生实际发放和扣款。

| 入口/selector | 累计 max-credits | total-timeout 秒 |
| --- | ---: | ---: |
| `run_real_v3_template_shoots.py` 单项 | 1000 | 7200 |
| `run_real_upload_reshoot.py` | 750 | 4200 |
| matrix `paid_v3_seawater_single` | 750 | 4200 |
| matrix `paid_v3_trouble_batch` | 1500 | 4800 |
| matrix `paid_v3_trouble_sequential` | 1500 | 10800 |
| matrix `paid_duplicate_confirmation` | 1000 | 4200 |
| matrix `paid_cancel_after_acceptance` | 1000 | 4200 |
| matrix `paid_generation_change_mind` | 1000 | 7200 |
| matrix `paid_edit_change_mind` | 1（非生成费用上限） | 4200 |
| matrix `paid_restart_after_acceptance` | 1000 | 4800 |
| matrix `paid_edit_restart_mid_execution` | 1（非生成费用上限） | 4800 |

两项重启必须最后独占执行，并加 `--allow-service-restart`。执行前核对代码中准确两个 media 服务与实际部署清单；不以该开关授权任何别的服务或时段。其余入口不要传重启开关。每项结束核对原 provider/request/task、所有分配与 gateway 请求、准确自有删除作业/账号以及残留租约；unknown 保留原数据，停止新任务，不自动重新跑失败 case。已有同一调用的报告与错误保留。

## 验证与局限

直连版使用 test_material_shoot_direct、test_legacy_paid_budget、test_legacy_paid_boundaries、test_legacy_shoot_capture、test_generation_domain_budget、test_generation_domain_capture 做离线单测。受控 SQL 和过程日志仅验证判断逻辑。上线前仍须在授权验收阶段完成新查询执行计划、真实服务、原供应商任务及完整过程证据核查。历史按资产名前缀的执行计划不能用于证明当前按资产 ID 查询的性能。

## 中性三镜付费对照

两项独立新增用例均为无人物的自然风景和陶瓷静物。保留原有模板 Case 的身份、预检与阻断结果。对照只验证真实工具到生成交付，不代表角色或模板能力，也不覆盖同一账号多订单并发或浏览器确认。

| 正式 Case | 选择器 | 提交方式 | 累计积分上限 | 默认总时限（秒） |
| --- | --- | --- | ---: | ---: |
| RM-PAID-CONTROL-BATCH-001 | paid_control_batch | 同一方案、一次 batch 审批、一个 job、三明细 | 1000 | 4800 |
| RM-PAID-CONTROL-SEQUENTIAL-001 | paid_control_sequential | 每镜独立自有测试账号、会话、方案和 smoke 审批，按镜头顺序串行三次 | 1000 | 10800 |

使用既有真实素材拍摄入口，仅取平台共享依赖。固定 free_create 的三段文本，禁止参考素材、对白和音频。按 [ai-tool 价格映射](providers/ai-tool-prices.md) 核实 Ark sed2 A2-T1，4 秒、480p、16:9、静音，每镜 200 积分，合计 600。用户标价与供应商成本分开。执行前锁定原方案和每镜提示词摘要，实时报价、单价或审批摘要漂移均停止。仅走既有 Tools.approval、测试授权与 submit_when_admitted。测试直接授权限自有账号及当前工作区，不能据此推断用户已确认。

### 设计与恢复矩阵

| 观察点 | 允许的下一步与核验 |
| --- | --- |
| 授权、日志、目录、规格或预算不符 | 新选择器仅显式单选。没有服务日志不启用。未达整组预算、超上限或当前模型无权报价均拒绝，禁止换模型或降级。 |
| 生成前 | 原私有日志先写自有 uid/cid/turn/lease、原方案、审批、报价与预留。生产端同事务消费审批、冻结和入队，每镜以 job 和 target 绑定唯一原请求。 |
| 不明、超时、中断、失租、取消或拒绝 | 停止开始下一个订单，保留原记录。按原身份只读核对任务、流水和送达，禁止重跑未决单。原服务按既有授权和租约处理取消、迟到、超期及解冻。 |
| 远端完成但下载、回读、归档或验收失败 | 只能回收原结果，部分成功不得通过。禁止重新生成及手改冻结余额。 |
| 交付 | 按同一任务核对审批、执行绑定、供应商唯一提交和原号查询、账本、发布的 Take、BOSS 原件摘要及 ffprobe。每单一次发放、一次冻结、每镜恰一次核销，余额与冻结均归零。顺序组等待上单结清、清理确认后再创建。 |
| 验收与清理 | 必须关联四阶段完整服务日志、实际工具、原始工作进程及自有清理回执。缺证或异常不记通过。人工复看三段成片确为无人物静物或风景，机器规格和摘要不能证明画面语义。 |

不增加生产查询、服务、路由或配置。账本沿用按 owner 限六行检查，审批、任务、执行、原件复用现有有界查询。每项最多三次生成及三份原件回读。仅用于专项独占验收，不构成容量测试。开发阶段只做静态和离线单测，尚未产生实单证据。

完成复审并单独获得付费授权后，按上述 ID 分别生成私有单项 manifest，沿用统一 runner。保留原选择器，换用新建 0700 私有目录中的 --output，向套件显式传 --max-credits 1000 及每个实际服务文件的 --process-log，外层 runner 同步采集，超时须覆盖套件总时限与清理。授权开关仍为 XIAOBAI_RUN_PAID_MATERIAL_SHOOT=1。两项分开核算，整轮授权不足时不得开始下一项。
