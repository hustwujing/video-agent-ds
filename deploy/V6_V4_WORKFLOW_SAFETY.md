# V4 两个线上工作流的原提交保护

入口均为 `tests/run_real_v4_workflows.py`，分别使用 `--case discovery` 和 `--case script`。原 selector `live_v4_discovery` / `live_v4_script`、manifest ID `RM-V4-LIVE-DISCOVERY-001` / `RM-V4-LIVE-SCRIPT-001` 不变；这不是新增两个真机 case。本次没有修改产品或共用 Client；manifest 仅同步上述两项清理范围文案，1029 项的 ID、selector、command、参数、policy 及其余字段完全不变，也没有执行线上工作流、云请求或 SQL。

## 原身份与未知请求

注册、创建会话、消息、卡片回复、上传意图/完成全部委托 `run_real_user_chaos_matrix.Client`。共用 `UserJournal` 在第一次提交前保存原账号凭据，在每次 mutation 前保存准确 method/path/body、原 request_id 和实际尝试计数。它位于 DATA 下独占私有目录，含敏感凭据，只能私有保留，不得打印或提交。工作流报告只引用该 journal 路径及非敏感 owner/conversation/turn/asset 身份。

专用 `--output` 必须为 DATA 下未存在、无符号链接的私有文件；父目录由当前用户拥有且权限 0700，文件为 0600。报告最多 256 KiB、32 次工作流提交和 24 个步骤，更新使用同目录临时文件、文件 fsync、原子替换与目录 fsync。创建失败、提交前保存失败或收到原回执后保存失败均停止后续工作，并阻断共用 journal 的新副作用。

共用 Client 对 transport timeout、未知 HTTP 5xx、重定向或畸形响应不自动重发；原请求保留并阻止下一次提交。只有明确返回 `503 + waiting=true` 的入口拒绝，才按原完全相同 request/body 在剩余期限内最多尝试六次。原用例的两次幂等验证仍保留：只有第一次响应已确认后，才显式再次提交相同 request_id/body 并断言响应相等。这不允许重放未知提交。

原 `discovery()`、`script()` 两个业务函数全文保持不变，包括刷新原卡、预览、准确选择幂等、文本附件原 turn 回执、修改剧本使旧卡失效、原版本确认幂等及不得获得生成授权。没有将脚本步骤换成 mock 或跳过真实业务。

## 时间、字节与费用边界

业务段有 1800 秒主线程总墙钟；复用共用 deadline 实现，嵌套调用不能延长外层截止。API 单次最多 60 秒，响应 2 MiB、请求 256 KiB；共用原提交 journal 最多 128 个 mutation。卡片/idle 轮询每次最多 420 秒且不超过业务总截止。原 SQL 驱动超时保持不变。

上传复用原 Client 的有界提交与原上传身份，当前工作流仍只上传固定的小文本。预览保留真实 HEAD、Range 0–127、完整图片 GET 和未登录 GET 四步；每步最多 45 秒、读取 8 MiB+1 哨兵，只向原 API origin 发起鉴权请求。已登录 GET 或 HEAD 收到 307 时仅允许一次独立请求配置的 HTTPS BOSS origin 签名地址，沿用同一墙钟上限，按签名保留原方法，仅 GET 可复制固定 Range，不携带登录凭证，拒绝二次跳转。匿名请求禁止跳转。HEAD 长度和范围分母须与整件大小一致，范围字节逐一比对完整图片前缀。匿名请求使用独立空 CookieJar，并移除本地验收注入的 Cookie。原状态、范围、类型、非空字节、SHA 和 401/403 断言仍保留。

导演与搜索模型仍可能收费，依赖当前产品的请求数、token、总时间和全局容量门禁；真实配置快照在共用 journal 中。此入口不授予生成审批，也没有伪造生成报价或金额硬上限。不得把显式开启 canary 开关解释为允许新生成。

## 清理与结果

原 `finish()` 继续核对自有任务终态、无未决 discovery 请求、没有 provider 生成、所有原 turn 完成。完成这些断言只保存 `business_passed=true`；随后才使用共用 Client 的原会话 DELETE、后台删除完成核验、原 session logout 和准确账号归档。最终清理及报告持久化完成后才输出 `passed=true`。

业务异常或未知提交保留原会话，不自动取消/删除，不通过重跑入口恢复。报告保存实际已完成步骤，最终 stdout 仍带准确 selector、business/cleanup 状态和失败类型。清理或最终保存异常不能覆盖原业务异常；业务成功但清理失败依旧输出 `passed=false`、`business_passed=true`，不隐藏原结果。

本次没有新增过程 hooks，原角色日志/工具路径缺口仍需统一 runner 采集与独立验收。业务通过不能冒充 `process passed`；报告明确标注仍需原日志复核。

## SQL 范围与验证

专用文件原 9 条 SQL 的文本及顺序逐条 AST 比对完全相同：`idle` 两条原 cid 活动任务查询；`finish` 四条原 cid 的 jobs、discovery attempts、provider、turn 查询；`discovery` 一条原 turn payload 查询；`script` 两条原 run 确认/审批查询，合计 9 条。没有新增 DDL、SQL 字面量或生产查询路径。

新入口复用共用 `Client.start` 已存在的单次 `accounts.username LIMIT 1` 查询取得实际原 owner，成功清理复用共用精确清理协议；这些是已有 helper，不复制新 SQL。原查询的执行计划未在本次重新测量，不把源码未变或离线测试称作真实 SQL 通过。

18 项普通离线测试及 1 项原 loopback 下载回归通过，使用真实私有文件/原子保存和真实 Client journal，SQL/网络连接显式阻断，HTTP 在 opener 边界受控。覆盖原 intent 先于请求、未知/5xx/畸形回执一次调用、明确准入拒绝不换身份、真实 fsync 故障、总墙钟、预览范围/未登录/字节/重定向检查、清理后确认和原异常优先。首轮一个测试夹具漏设 cid 的错误日志保留，修正测试初始化后重跑通过，没有放宽原断言。

```bash
PYTHONPATH=.:tests:dsh-worker TMPDIR="$PWD/.data/source-migration/tmp" \
  .venv/bin/python -m unittest tests.test_v4_workflow_safety -v
```

提交部署并核对当前配置后，两个用例各执行一次，使用不同的全新私有输出：

```bash
XIAOBAI_RUN_REAL_V4=1 PYTHONPATH=.:tests:dsh-worker \
  .venv/bin/python tests/run_real_v4_workflows.py --case discovery \
  --output "$XIAOBAI_DATA/real-machine-results/<新0700目录>/discovery.json"
XIAOBAI_RUN_REAL_V4=1 PYTHONPATH=.:tests:dsh-worker \
  .venv/bin/python tests/run_real_v4_workflows.py --case script \
  --output "$XIAOBAI_DATA/real-machine-results/<另一个新0700目录>/script.json"
```

必须通过统一 runner 保存完整 stdout 和角色日志；现有 failed/needs_review 报告不覆盖。standalone browser unit39 不在本次修复范围，另行检查。

### 导演换批与原卡片绑定

仅消费当前轮次的可信输入。交互刷新使用服务端写入的 id、revision 和 refresh_spec。
换批调用 ask_user 时省略 run_id，由服务端从原卡继承。显式传入不一致的值须拒绝，纠正提示要求移除该字段，不回显传入值。
检索回调使用 Media Worker 交接的 interaction_refresh，图片或视频组由本次回调同模态的唯一组约束。
禁止按会话最后一张卡、标题或工具正文猜测归属。模型省略标识时由宿主绑定，明确冲突在制作预览前拒绝。
原操作标识、类型、单多选和所属方案保持一致。无候选且确需文字澄清时可单独发文字卡。

沿用原调用事务的工作区、租约、持卡轮次、单项替换、版本、撤销、重复回执及过期检查。
进程中断后仍由原检索及原回调接续，不能靠补发请求或新建同类卡绕过。DSH 工具和提示同步发布，
同配置的导演实例在空闲窗口一并重启。无需迁移或重启媒体服务。回滚恢复原导演版本并检查进行中的换批。
验收必须核对原 gate_id、revision 加一、旧组停用、旧版本拒绝与一次选择回执；失败不得改点另一张卡。

## 导演纯文字澄清卡

本次同步更新导演运行提示、指南、MCP 说明及选择卡校验提示。文字澄清选项只需 id、label，省略 ref_token。图片和视频仍按实际令牌核验归属，原片直发选项仍由宿主追加。既有卡片和回执不改写。并行卡、重复回复、取消与过期仍按原卡版本及租约校验，不扩大重试次数，不重发未知请求。

在空闲窗口将同一版本发布至全部导演实例并重启常驻 Harness，检查实际加载的提示及 tools/list。无需 SQL 迁移、配置或限额变更。回滚恢复同一批文件并重启导演。离线核查使用 test_ask_user_text_contract 和 test_director_routing_contract，覆盖原片直发开关两种配置。正式复验 RM-USER-CONFLICT-001 时核对首次 ask_user 的实际工具路径、mcp.end、文字卡和选择回执。首次报错后纠正成功仍按原过程门禁判定，禁止忽略错误或记录用户输入原文。
