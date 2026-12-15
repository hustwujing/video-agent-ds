# V3 十阶段真机入口的原身份保护

实际入口为 `tests/run_real_v3_stage_matrix.py`。原十个 `RM-ADAPTER-*` ID、selector 和业务步骤保持不变，一次执行同时覆盖十项。没有修改产品、公共 manifest 或云任务；本次只完成离线组件验证，不能将其算作十项真机通过。

## 提交与失败边界

入口首先检查原 `XIAOBAI_RUN_PAID_MATERIAL_SHOOT=1` 门控，未开启时不创建夹具、不读 SQL、不调用远端。第一至六阶段仍包含素材读取、本地 CLI/FFmpeg、对象上传及计划视图；它们没有生成调用。后四阶段各提交一次 `video_read`、`reference_discover`、`reference_analyze` 和 `agent_edit`，仍有真实模型或沙箱费用。这里没有生成报价，也不把模型/沙箱配额伪装成信用点硬预算。

新 journal 只允许 DATA 下新的私有路径，父目录属当前用户且权限 0700，文件 0600、拒绝符号链接/覆盖。预分配的原 owner、conversation、turn、lease 和人工账号名称先落盘；创建夹具、对象保存、工作区发布、换 turn、媒体提交及原 turn 完成均先写 intent，再执行一次实际操作，最后写原回执。更新采用同目录临时文件、文件 fsync、原子替换和目录 fsync。最多 256 KiB、24 个操作和 10 个阶段；超过边界或落盘失败都阻止后续调用。私有 journal 包含 lease，不得纳入公共日志或 Git。

任何提交异常、提交成功但回执落盘失败、进程中断，都不能重放入口来“恢复”。它们保留原身份，停止后续阶段并跳过自动清理，由独立只读对账确认原操作。已知媒体终态写入原 job ID 和 status；供应商错误正文不输出到 stdout。既有任务结果仍是完整错误详情的权威来源。

换 turn 的事务按 parent → 原 completed turn → parent CAS → 新 turn → 素材引用的顺序执行。校验原 owner/lease/director_turn、有效期限与未取消状态；取消字段为 `DATETIME NULL`，使用 `IS NULL`，不能用 `=0`。旧 turn 的完成复用 `run_real_material_shoot.complete_seed`，保留原 parent 围栏和 running→completed CAS。新身份只在提交和 journal 回执持久化后替换内存身份。text 沙箱请求显式传 `expected_artifacts: []`；这表达最终工具协议，不把旧直调路径的缺省值误报为已证明的产品故障。

每一阶段完成后即时保存业务结果，但最终清理前不输出 `passed:true`。失败也保存实际已执行 selector、完成阶段及当前失败阶段。正常退出只有十阶段业务成功、原账号/会话清理完成并写入最终回执后才输出通过；否则保留 `business_passed`、清理状态和非零退出。原业务异常优先，附加清理/证据错误不能覆盖它。原 `cleanup` 的未决 provider、discovery、沙箱、有效工作和取消保护保持不变。

明确来源拒绝仍按现有 completed partial-result 协议验收：核对四种固定 warning code、reference_research phase、none 副作用、retryable=false、固定文案/指导、原排查编号与有界计数，保存实际 user_message。原 412 来源拒绝等不会被伪称“没有结果”；后续分析仍使用原上传资产，不依赖搜索候选。真正 failed/unknown 媒体任务仍停止后续阶段，不扩大异常豁免或过程 policy。

## 资源上限

整个业务段使用主线程 7200 秒总墙钟，异常继承 BaseException 避免被 SDK 的普通 Exception 重试分支吞掉；不创建额外计时网络线程。原 SDK 自身的传输线程和连接/读取/重试上限不变。原 CLI 共 8 次，两次合成为 600 秒，其余 45 秒。每个原媒体任务最多等待 1200 秒；沙箱收尾最多 300 秒，每 2 秒检查一次；业务 alarm 退出后，原会话清理由新的 300 秒总墙钟包住，包含原归属/未决资源检查、提交删除、等待删除和账号归档，不能仅把后台删除的 300 秒轮询称为整个清理期限。SQL 驱动自身超时仍生效。清理超时记录 `StageDeadlineExceeded` 和未完成，不覆盖原业务异常；超时不会创建新媒体任务、续原人工租约或重放供应商请求。

本入口局部 `wait_job` 替代对公共同名 helper 的调用，公共 helper 及其他入口不变。每次通过原 job 唯一键读取一行，SQL 使用 `OCTET_LENGTH` 与 `CASE` 将超过 256 KiB 的 JSON 结果变为 NULL，并返回实际字节数；应用在解码前拒绝超限。返回的原 id/cid/owner/turn/kind 必须全部吻合，不接受其他任务的终态。每 3 秒至多一轮、1200 秒至多 400 次精确查询，每个任务独立等待；四个任务顺序执行，读完事务才休眠。NULL、failed、cancelled 保持原语义，缺行/身份不符/结果超限/超时不触发新提交。256 KiB 是本验收入口的结果读取边界，不改变产品存储上限或截断原结果。

报告记录真实生效的 review/discovery/analysis 模型次数和时间、沙箱请求/token/时间/全局槽位配置。四个原媒体提交顺序执行，不并行提高额度。原任务尚未终态、结果不明或证据失败时不进入下一个阶段。这里不宣称请求数上限等同金额上限。

## SQL 清单与待验证事项

没有 DDL 或新索引。入口中的九个 SQL 调用点如下；表名、字段和索引来自当前 schema。`seed_parent`、`complete_seed`、素材 pin/release、原媒体提交及清理 helper 继续复用当前事务协议。

|函数/操作|准确范围与预期访问路径|最坏返回/锁行|
|---|---|---|
|`new_turn` 原 turn SELECT FOR UPDATE|`turns FORCE INDEX (uk_turn_id)`，原 id/cid/owner、completed、cancel NULL，LIMIT 1|1|
|`new_turn` parent UPDATE|`conversations` 原 id 唯一键；owner、旧 lease、旧 director_turn、期限和取消 CAS|1|
|`new_turn` INSERT|一个预分配 id 的人工 turn，无冲突重试|1|
|局部 `wait_job` SELECT|`media_jobs FORCE INDEX (uk_media_id)`，原 job，LIMIT 1；结果 JSON SQL 侧 256 KiB 哨兵|1；超限只返回字节数，不传原 JSON|
|`wait_cleanup` job SELECT|`media_jobs` 原 id 唯一键加原 cid|1|
|`wait_cleanup` attempts SELECT|`sandbox_allocation_attempts FORCE INDEX (uk_allocation_attempt)`，原 job，按 attempt_no，LIMIT 65|64 + 1 哨兵|
|`publish_workspace` UPDATE|已持有原 parent 锁，原 cid 的 workspace/run 更新|1|
|`publish_workspace` asset INSERT|一个 journal 预分配 asset id，绑定原 cid|1|
|`publish_workspace` conversation SELECT|原 cid 唯一键，原事务内返回实际视图输入|1|

沙箱查询包含软归档的原 attempt，不能以过滤归档或空结果证明清理；至少一条原 attempt 且全部 retired、原 job phase=done 才通过。65 行触发保留，不截断当成功。删除了旧无界 COUNT。最多约 150 轮 × 每轮两条精确查询，是单个串行验收夹具的有界轮询例外，不引入生产轮询路径。

r8 结束后，按单独授权对已完成的原自有图片夹具做了 6 条准确 `EXPLAIN FORMAT=JSON`，没有执行 DML 或 EXPLAIN ANALYZE；所有事务最终 rollback。另两条单行 INSERT VALUES 不适用查询计划且未执行。parent CAS、workspace UPDATE 均为 `uk_conversation_id` range、估算 1 行；conversation SELECT 为同索引 const、估算 1 行；原 job attempts 为 `uk_allocation_attempt` ref、估算 1 行且无需 filesort。原 turn 与 media job 的活动过滤在已归档夹具上返回 `Impossible WHERE noticed after reading const tables`，明确不冒充真实状态转换、锁竞争或扫描实测。私有原计划为 `.data/source-migration/v6-stage-journal/actual-explain.json`。实际并发取消/rollback 的 SQL 状态测试仍未执行。

后续执行前审查发现旧版最终清理没有整体墙钟、公共等待器读取完整结果 JSON；两项均在本入口局部修正。新增 SELECT 的准确查询 SHA256 为 `8ba64dca4182b93d5434bc272d18c84350233ac5ba82ab047e87da8a5aadd788`。新的只读原计划 `.data/source-migration/v6-stage-execution-bounds/actual-explain-v1.json` 保存原已归档自有 job 的准确查询（空匹配），以及仅用于证明原唯一键访问的 `is_deleted=1` 诊断探针（`uk_media_id` const，估算 1 行）；后者不是运行查询通过证据。没有 DML/DDL、新测试库或云调用，没有以归档原行假称活动状态、256 KiB 临界值的真实 MySQL 行执行或并发已验证。

## 离线验证与之后执行

21 项普通离线组件测试通过，覆盖门控先于任何调用、真实文件权限/原子保存、提交前保存失败、未知原提交仅调用一次、回执保存失败、阶段即时保存/清理后发布、原异常优先、parent/旧 turn CAS、取消、原终态失败、attempt 哨兵、字节/操作上限及真实主线程墙钟恢复。测试阻断 SQL 与网络；不构成真机过程 gate。

最终 26 项普通组件测试全部通过，保留上述 21 项并新增 5 项：真实 SIGALRM 中断清理（有/无原业务异常）、SQL 字节哨兵/准确身份、结果超限/缺行/等待超时、原 cancelled 终态。新增 SQL 的普通测试使用受控 cursor，实际 MySQL 仅完成上述 EXPLAIN；不能混称真实业务执行。原十个阶段断言未删减，清理成功前不输出通过。

```bash
PYTHONPATH=.:tests:dsh-worker TMPDIR="$PWD/.data/source-migration/tmp" \
  .venv/bin/python -m unittest tests.test_v3_stage_journal -v
```

完成提交部署及服务/配置核对，并确认本节剩余 SQL 状态验证边界后，唯一的新执行命令形状为：

```bash
XIAOBAI_RUN_PAID_MATERIAL_SHOOT=1 PYTHONPATH=.:tests:dsh-worker \
  .venv/bin/python tests/run_real_v3_stage_matrix.py \
  --output "$XIAOBAI_DATA/real-machine-results/<新的独占0700目录>/report.json"
```

必须由统一 runner 保存完整 stdout 和实际角色日志。该入口目前只新增业务/原身份 journal，没有伪造过程 hooks；日志或工具路径证据缺失依旧为 `needs_review`。同一输出拒绝覆盖；新路径不是重放原未知任务的许可。原 45 秒付费任务不属于本入口，继续仅核查原身份，禁止重生成。
