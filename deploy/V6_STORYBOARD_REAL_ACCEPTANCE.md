# V6 分镜真实模型专项验收

2026-12-15 执行结果：**修复后的原结果回收 business/process passed，完整分布式验收仍 needs_review**。真实模型链路发现非法 JSON 和抽象角色槽位契约不一致两项问题，保留原失败；JSON 约束修复后的 create/revise 原结果已成功完成整批替换和重放。累计两组独立 case、共 4 个真实模型请求，恢复阶段 0 个新增请求。没有生产业务数据/配置变更，没有提交或部署。

## 边界与执行方式

新增 `tests/run_real_v6_storyboard.py` 使用当前宿主 `shared.storyboard_transport`、`hy4-flash`、HTTPS 模型网关及只读原凭证；不注入模型响应，不覆盖 transport、SQL、CLI 或对象实现。隔离 MySQL 仅允许 loopback:13307、随机专属数据库；对象只允许新建工作树 `.data/source-migration/` 子目录，拒绝 BOSS/S3 bucket。实际执行 `mcp.call_tool → Tools → Runtime → 原请求账本 → HTTPS transport → 原响应 checkpoint → owner_exec CLI`。

这是 **direct_tools + 真实远端模型**，不是主导演自主选工具、完整 DSH 调度、生产 BOSS 或多实例恢复验收。复用 `scripts/real_machine_hooks.py::DirectToolEvidence` 收集真实调用与执行断言，并独立用 `ProcessCollector` 检查结构化错误、退出码和日志来源。hook 的 `isolated_process` 结论仅覆盖宿主；远端网关内部日志没有获取，不能扩写为分布式全链路通过。

运行前加载隔离 MySQL 凭证，仅给进程传只读 `XIAOBAI_VISION_API_KEY_FILE` 路径；不在命令或日志打印密钥。默认仅配置预检，只有 `--allow-real-model` 执行真实请求。命令形态：

```bash
XIAOBAI_DB_HOST=127.0.0.1 XIAOBAI_DB_PORT=13307 \
PYTHONPATH=.:tests:dsh-worker .venv/bin/python tests/run_real_v6_storyboard.py \
  --output .data/source-migration/<new-private-run> --allow-real-model
```

## 有界设计与恢复矩阵

用例为同一 task 的 create → 最多一次 reply → plan_init → revise → plan_patch 整批替换。最多 3 个真实模型请求，均使用原任务和全局导演请求账本；create/revise/plan_patch 重放不得增加请求、预算或归档。工具没有生成媒体授权。保留线上数值默认：每步 180 秒、输出上限 16384 tokens、task 累计最多 8 次/1440 秒；用例只走上述最多 3 步，不扩大配置。最终脚本增加 1800 秒进程内总截止检查，日志最多 1 MiB，达到上限标记证据不完整并继续有界收尾。不是十万用户并发或长时间稳定性证明。

| 情形 | 必须采取的动作 | 本次证据 |
| --- | --- | --- |
| 配置/隔离条件缺失 | 模型调用前拒绝，输出具体缺口 | 最终预检通过，未创建 SQL 库或请求模型 |
| 已完成 create 重放 | 复用原回执，不新增请求 | 原 create 被读取四次，原请求仍只有一个 |
| 明确需要澄清 | 相同 task/revision 最多一次 reply | 本次模型直接完成；真实 reply 未覆盖 |
| 传输 unknown/取消/超时 | 停止新调用，保留库、原身份和对象，禁止自动重跑 | 本次未发生；已有生命周期故障测试另计 |
| 模型完成但本地验证失败 | 原账本 completed；失败包含 phase/retryable/side_effect_state；保留原 response_ref | 本次 revise 实际发生，已核验 |
| 测试本地断言错误 | 保留原失败；仅所有原请求明确 completed 且无请求错误时允许一次显式接续 | 首轮字段映射断言错误修正后，沿原 create/plan receipt 接续，无重复模型请求 |
| 整批替换成功 | 原分镜完整归档一次、顺序/删除/新增准确，重复调用不再归档 | 本次被 revise 失败阻断，未执行，不记通过 |
| 完成后的清理 | 成功可删除自有隔离库，私有证据保留；失败保留原库和对象 | 本次失败保留，不删除或重置原任务 |

`--resume-completed` 不对 unknown 放行，不改变原租约或请求时间，不修补模型正文；只允许一次显式接续。模型操作本身验证失败时也不自动重发。所有查询按当前专属 conversation/input/task 定位、LIMIT 4 检查至多三个请求，没有生产查表、JOIN 或全表扫描。

## 实际结果与证据

私有根目录：`.data/source-migration/v6-storyboard-real-20261216-01/`。目录名是固定测试标签，执行时间以 JSON Unix 时间戳为准。

1. 首轮 45.125 秒。模型返回合法 completed 对象，2 镜头；HTTP 原请求及 provider request ID 落账。create 重放复用原结果，plan_init 实际 owner CLI 成功。测试首版误比较 `visual_action` 原字段，而编译器合法映射为 `visual_summary` 和 `shot_spec.motion_and_camera`，因此本轮报告 failed。修正仅在测试断言，不更改运行代码、不抹除原失败。
2. 同库同 task 接续 39.984 秒。原 create/plan_init 均复用回执，精确空间布局、blocking/beats 和动作字段映射通过；仅新增一条 revise 请求。
3. revise 模型已完成（HTTP 200），可见响应 2021 字符；前 2020 字符为完整 `a2a_state=completed`、1 镜头对象，最后多一个 `}`。当前解析器拒绝，错误 `invalid_input / response_validation / retryable=false / side_effect_state=completed`。`tool.retry.blocked(reason=side_effect_completed)` 已记录，不把已完成请求误记为未受理。
4. 只读原任务 get 保留同一结构化失败；查询前后原模型请求数均为 **2**，工作区完全未变。原两请求均 completed，两个 provider ID 不同且分别绑定原 revision，没有 unknown、未决媒体任务或第三次模型调用。revise 的原 response checkpoint 存在。

证据文件：

- `report.json`、`process.jsonl`：首轮原失败，12823 字节、37 条过程观测、1 条测试失败信号。
- `resumed-1797335877812398640-report.json`、对应 `-process.jsonl`：接续原失败，17934 字节、42 条过程观测、6 条关联失败信号（同一解析失败的 CLI/工具传播，不是六次请求）。
- `independent-process-review.json`：独立扫描两份完整过程日志，没有采集截断/缺行标记；保留失败信号，未豁免为通过。
- `raw-response-diagnosis.json`：只读原响应的字符数、hash、合法前缀范围与尾部标点；不输出正文或私有推理。
- `original-get-check.json`：原失败状态、结构化错误、原请求数 2→2、工作区保留。
- `.data/source-migration/v6-storyboard-real-preflight-final-20261216/report.json`：最终配置预检；不是业务通过。

保留的隔离数据库 `xiaobai_claim_check_v6_real_b2dc799e5927` 仅含本例数据。当前任务 revision 2 为 failed/side_effect completed；第一次成功分镜和计划仍可追溯。原响应完整保留，任何恢复必须使用这个 response_ref，不能为了通过用例新建模型请求。

## 首组失败后的缺口

首组结束时，完整成功链路、真实 reply、整批替换、远端网关内部日志、主导演自主工具选择均未通过。源码 parser 不接受末尾多余右括号；运行层 get 仅允许 result_storage/publication/recovery 失败重解释原响应，不允许 response_validation。后续选择是增加请求 JSON 约束并新建明确修复回归，保持严格解析；本脚本禁止自行截断/修复正文或注入“成功”对象。

首组后，脚本增加结构化失败透传给 hook、独立日志复核、总截止与一次接续保护；`py_compile`、`git diff --check` 和无模型预检通过。其后真实执行范围见以下独立回归和原结果恢复，未触发的边界分支不算云端验证。

## JSON 输出约束修复后的独立回归

主负责人在真实请求中增加 `response_format={"type":"json_object"}`，保持本地严格校验，不重新解释前一失败响应；另明确授权新的修复回归身份 `v6_storyboard_json_mode_regression`，不是自动重发旧请求。私有目录 `.data/source-migration/v6-storyboard-json-mode-regression-20261216-01/`，独立库 `xiaobai_claim_check_v6_real_649ccacbdbfc`。

此次执行 90.376 秒，两个真实请求（create/revise）均 HTTP 200、completed、合法 JSON，各自原 provider ID 落账；create/revise 重放没有第三个请求。create 的 2 镜头通过真实 CLI 注入，revise 返回 1 镜头 `ticket_closeup`。本次实际运行了新增日志复核/错误透传逻辑，但没有触发日志上限和总截止分支。

**本轮仍为 failed**：实际 `plan_patch → plan-storyboard-replace` 拒绝 `分镜引用未绑定的角色槽位：ticket_closeup`，错误完整保留 `invalid_input / input_validation / retryable=false / side_effect_state=none`。两版模型 artifact 都声明 `present_slots=[Slot_Lead_A,Slot_Support_B]`；初建计划原样保留这些抽象槽位，但 `present_pack_ids=[]`、`shot_spec.slot_bindings={}`。初建允许抽象角色而替换要求绑定素材，构成两条路径的实际契约不一致。诊断在 `slot-diagnosis.json`；脚本没有删除或伪造模型槽位来绕过校验。

本轮 `report.json` 内含原身份、原请求、代码 hash、配置、实际工具顺序及独立过程日志复核，`process.jsonl` 完整保留。失败库/对象均保留；运行实现修复后可沿同一 task revision 2 的已完成原结果验证替换，不需要新增模型请求。脚本的显式接续允许读取已完成历史 revision 的原 result_ref，以免把 revision 1 的回执误配到最新 revision 2 artifact。

## 抽象角色修复与原结果恢复

按主负责人授权，仅修改 `core/orchestrator.py::_compile_storyboard_revision` 的角色槽位处理：无真实绑定时允许最多 24 个抽象角色名称，保留镜头 `present_slots`，`present_pack_ids=[]`、`shot_spec.slot_bindings={}`；不生成虚假 pack 或引用。已有真实绑定时仍要求精确原槽位，未绑定槽位继续拒绝，真实绑定和原素材引用保持。新增顶层可见槽位/pack 集合与初建保持一致；编译器 spec 只包含真正绑定的槽位。没有增加 SQL、网络请求、池或历史处理逻辑。

`tests/test_v6_storyboard_revision.py` **12 项通过，0.117 秒**。新增实际初建/替换一致验证、抽象槽位不伪造素材、旧计划档案字节保持；已有真实绑定验证增加未知槽位拒绝、精确可见 pack 保留；原并发、历史、Take、回滚和资源边界测试继续通过。日志 `.data/source-migration/v6-storyboard-slot-fix.log`。

随后以 `v6_storyboard_slot_recovery` 身份、同一修复回归库/会话/task 执行 `--resume-completed --replay-only`。每个模型工具调用前必须找到 completed 原操作回执；没有回执则在调用前拒绝，不可能创建新模型操作。本次 **2.968 秒 business_result=passed、process_result=passed**：

- 原 create/revise 各重放两次，均复用原 identity；实际模型请求仍为 **2**，预留预算仍为 **56135 tokens / 360 秒**。
- 实际 `plan_patch → owner_exec → plan-storyboard-replace` 成功，2 镜头完整替换为 `ticket_closeup` 单镜头；空间布局、blocking/beats、动作映射逐字段一致。
- 第二次 plan_patch 复用回执，workspace manifest 不变；历史只归档一次，旧两个镜头完整保留。
- 全部已受理请求 completed，无 unknown，无新媒体任务。独立过程日志 26532 字节，完整无截断、无错误观测。
- 成功后只删除本组隔离库 `xiaobai_claim_check_v6_real_649ccacbdbfc`，对象和全部失败/恢复证据仍保留。首组非法 JSON 失败库仍保留，不能据此说旧失败已修复。

恢复证据为修复回归目录内 `resumed-1797336307845254439-report.json` 及对应 `-process.jsonl`。旧 `report.json` 和日志未覆盖。最终总体仍标记 `needs_review`：远端网关内部日志、主导演自主工具选择及实际 reply 没有覆盖；本次成功不能消除这三项验收边界，也不能覆盖前两轮真实失败。
