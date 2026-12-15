# Legacy 付费真机入口的原身份与资源边界

本次仅修改验收入口，不改变产品价格、审批、供应商、取消或恢复协议；原 12 个业务 selector 不变。原 45 秒任务只允许核查既有身份和证据，禁止由这些入口重新生成。规范依据为[外部副作用](../docs/standards/05-external-effects.md)、[数据库清单](../docs/checklists/database-change.md)与[测试发布](../docs/standards/12-testing-release.md)。

## 执行边界

`run_real_paid_matrix.py`、`run_real_material_shoot.py`、`run_real_v3_template_shoots.py`、`run_real_upload_reshoot.py` 均接受 `--total-timeout 1..86400`。该期限覆盖整次编译、报价、提交、等待、下载、核验及清理，不能每个 fixture 重置。原 `--timeout 1..2400` 仍是单任务等待期限，不缩减原业务步骤。缺省总期限按完整步骤累计：模板两项为 `2*(timeout+1200)`，三任务顺序用例为 `3*(timeout+1200)`，改变生成想法为 `2*(timeout+1200)`，批量/重启为 `timeout+2400`，其他单项为 `timeout+1800`；matrix 多选时求和。

总期限配置先落私有 journal，再进入 fixture。Linux 主线程 SIGALRM 抛出专用 `BaseException`，避免被 SDK 的普通 `Exception` 重试捕获；原外层更早期限不会被延长。超时先设置 `blocked`，原异常经入口持久化。提交中超时保留原 submit intent；清理中超时也不得再次删除、另建 fixture 或继续后续阶段。既有数据库事务会回滚 `BaseException`，未知已提交结果仍必须按原身份核对，不能把本地回滚推定为远端未受理。总期限不是新的外部计费上限，也不代替产品后台清理/原请求对账。

累计 `--max-credits` 仍必填、不可自动增加。真实原计划 quote 必须在审批/submit 前落盘并小于剩余额度；失败、取消、未知、落盘失败均不能自动退还后续可用额度。沙箱模型/租赁使用原产品请求数、token、执行时限和并发上限，独立记录；沙箱用例的 `--max-credits 1` 只是无生成任务的 CLI 正整数占位，不能解释为模型/租赁费用报价。

## 原产物与沙箱身份

公共 `wait_job` 保持原终态与3秒轮询，准确 `uk_media_id`/LIMIT1，SQL 投影限制 result 256 KiB。缺失、归档、字节哨兵异常均在 JSON 解码前停止，保留原任务不重放；生成域入口也导入此等待器，需联跑原 generation budget 普通回归。

- 结果资产只查本次自有 cid 和原 job 前八位文件名前缀，使用 `(conversation_id,is_deleted,name,id)` 索引顺序，先读最多 33 条再筛 video，超过 32 条失败。原 fixture 每 cid 只提交一个生成 job；该前缀不可泛化为多任务对话的归属证明。单条 `object_ref` 在 SQL 投影处最多 16 KiB，超出返回哨兵并拒绝下载。
- 单视频必须有合法正整数 size、SHA256，最多 256 MiB；整次累计下载最多 32 个/1 GiB，下载前持久预留，不因失败释放。复用原对象的 range/etag 接口顺序读取，单块最多 16 MiB（产品配置允许的最大值），不用 managed download 的并行线程；每次写盘前检查剩余字节，最终长度/hash 必须准确一致。原 ffprobe 的可解码、帧数、时长、横竖屏断言保留，新增 bytes/hash 证据。
- 精确素材包检查先按原 media task 的唯一索引读取最多 65 条引用，含归档记录作数量哨兵；不跨业务表 JOIN。最多 64 个去重 item_id 合并一个主键 IN 查询/LIMIT65，内存映射，缺失/重复身份拒绝，再按原 `is_deleted=0` 规则保留 packages 证据。不是逐素材 N+1。
- 原 sandbox job 的 allocation 以 `(job_id,attempt_no)` 索引最多 65 条读取，含归档；超过 64 条失败。清理要求原分配全部 `retired`，`expired_unknown` 不能冒充远端已销毁；不再用 COUNT 隐藏数量边界。
- 改变剪辑想法先持久化原 owner/cid/seed turn/lease、唯一新 turn、原 job 和 instruction hash。随后同事务按父租约 fence → 原 completed seed turn/owner/cancel-null 校验 → 插入新 turn → 原 sandbox update → 新 turn 精确完成 CAS 执行。父取消、失租、错 owner、原 turn 非 completed、job 已关闭或取消均不允许继续；update 拒绝/完成 CAS 失败会回滚新 turn 和修订。`cancel_requested` 为 DATETIME NULL，使用 `IS NULL`，不按布尔 0 判断。没有续租或恢复原执行权限。

## 待执行参数

本地精确包视图的真实 compiler + executor dry-run（禁止 socket、SQL 和外部命令 runner）确认：gesture_7s 选定 shot_01 为5秒/估算375 credits；filter 单人和双人原 script patch 后选定 filter_exec_001 均为5.5秒/估算412、实际参数duration=6；trouble选定三镜为3/7/6秒、合计估算1200。变体名不是单镜时长。此视图为原本地包字节，不能代替执行时最新SQL固定版本；已有原45秒任务是独立free_create/shot_01/45秒，不满足这批原模板、角色、prop等业务断言，禁止以其身份重生成或将它冒充这批通过。以下给出有余量的规划上限，不是当前正式报价或账单。每次使用新的、位于 DATA 的 0700 输出目录；不复用旧 journal。环境保持部署的真实配置并显式设置 `XIAOBAI_RUN_PAID_MATERIAL_SHOOT=1`。两种模板由一次入口依次覆盖，不为两个 selector 重复运行入口。

| 入口/selector | 累计 max-credits | total-timeout 秒 |
| --- | ---: | ---: |
| `run_real_v3_template_shoots.py` 两项 | 1500 | 7200 |
| `run_real_upload_reshoot.py` | 750 | 4200 |
| matrix `paid_v3_seawater_single` | 750 | 4200 |
| matrix `paid_v3_trouble_batch` | 1500 | 4800 |
| matrix `paid_v3_trouble_sequential` | 1500 | 10800 |
| matrix `paid_duplicate_confirmation` | 750 | 4200 |
| matrix `paid_cancel_after_acceptance` | 750 | 4200 |
| matrix `paid_generation_change_mind` | 1500 | 7200 |
| matrix `paid_edit_change_mind` | 1（非生成费用上限） | 4200 |
| matrix `paid_restart_after_acceptance` | 750 | 4800 |
| matrix `paid_edit_restart_mid_execution` | 1（非生成费用上限） | 4800 |

例如单次入口参数：

```bash
.venv/bin/python tests/run_real_paid_matrix.py \
  --case paid_v3_seawater_single --max-credits 750 \
  --timeout 2400 --total-timeout 4200 \
  --output "$XIAOBAI_DATA/real-machine-results/<new-private-batch>/single/report.json"
```

两项重启必须最后独占执行，并加 `--allow-service-restart`。执行前核对代码中准确两个 media 服务与实际部署清单；不以该开关授权任何别的服务或时段。其余入口不要传重启开关。每项结束核对原 provider/request/task、所有分配与 gateway 请求、准确自有删除作业/账号以及残留租约；unknown 保留原数据，停止新任务，不自动重新跑失败 case。已有同一调用的报告与错误保留。

## 本次验证与局限

57项普通离线测试通过（原legacy28、新边界14、相邻generation-domain15），覆盖真实 SIGALRM、请求内/清理内超时、预留落盘失败、字节超限/短读/hash 错误、数量哨兵、原取消围栏及 SQLite 的真实 NULL/CAS/rollback；本地 FFmpeg/ffprobe 保留原视频包/横竖屏断言。未执行付费供应商、真实沙箱、服务重启或 SQL 写入。这些组件测试不是云过程验收。

私有证据位于 WORK `.data/source-migration/v6-legacy-paid-boundaries/`。`actual-explain-v4.json` 包含 9 次真实 MySQL EXPLAIN 和 1 条 INSERT VALUES 不适用说明：资产走 `ix_asset_conversation_name_page`，task refs 走 `uk_material_task_ref`，64 项 IN 走 `PRIMARY` range/估计64行，allocation 走 `uk_allocation_attempt`，完成 CAS 走 `uk_turn_id`。已有归档原 turn/media 对活动条件无匹配，不能据此声称状态行为/并发通过。全部仅 EXPLAIN、普通事务最终 rollback；无 EXPLAIN ANALYZE、DML、DDL、建库。已有等待循环只读语句也一并复核，不重签生产 SQL 清单。

尚待提交部署后的真实原 case 验收；原全量报告及需要过程证据的状态不因本次组件验证升级。统一 runner 仍必须保存真实角色日志、工具路径、原任务账本/实际输出与完整清理证据，缺失保持 needs_review，不为计数重复云执行。
