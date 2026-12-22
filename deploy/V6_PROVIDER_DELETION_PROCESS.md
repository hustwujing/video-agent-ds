# Provider deletion 原身份过程验收

本次只扩展 `tests/check_provider_deletion.py` 与专用 `tests/v6_provider_deletion_hooks.py`，不修改产品代码、数据库结构、公共 collector 或公共 manifest。既有 8 个 selector 不新增、不删除；`test_late_terminal_receipt_races_cleanup_without_reopening` 的原 hook 与两次失租政策保持不变。注册入口为新 helper 的 **纯字面量 `POLICIES`**，包含全部 8 个 selector，`agent_required=false`。

## 实际调用与恢复证据

| 原 Case | 实际调用与断言 | 精确预期错误数 |
| --- | --- | ---: |
| RM-PROVIDER-DELETION-001 | 6 组 submitting/unknown/accepted × active/archived；实际删除入口分别核验错误 owner 404、原 owner 未决 409；SQL 保留原会话、任务及未入队状态 | 12 |
| RM-PROVIDER-DELETION-002 | 归档原拒绝记录仍占速率额度；第一次无上游提交，窗口过期后仅一次原键提交，受控 INVALID_ARGUMENT 保持原拒绝 | 3 |
| RM-PROVIDER-DELETION-003 | 原事务内实际 enqueue，显式 abort 后原 SQL 断言确认父状态与删除队列共同回滚；不是将 abort 构造成未发生的日志 | 0 |
| RM-PROVIDER-DELETION-004 | 保留双连接 barrier；两原目标竞争一个额度，实际受控 transport 仅一次；SQL 单记录与原 idempotency key 一致 | 3 |
| RM-PROVIDER-DELETION-005 | 原 2001 行历史、两次实际迁移、索引 EXPLAIN 与计数保留；真实错误索引第三次迁移明确拒绝 | 1 |
| RM-PROVIDER-DELETION-006 | 既有原删除与迟到回执竞争，保留最终账单/原 task ID，两次归档后终态写入被 lease fence 拒绝 | 2 |
| RM-PROVIDER-DELETION-007 | 归档 unknown 保留容量；迟到失租、回执冲突、提交/查询超时、原任务迟到完成、终态错误重复读取均沿原账本；实际新提交 3 次且每个原键最多一次，查询 task/project 与 SQL 一致 | 15 |
| RM-PROVIDER-DELETION-008 | queued/running/finalizing 三阶段，实际并发 process_one 与原 accepted 回执竞争；未决时不释放引用，对原请求明确失败后有界 drain；保留原夹具 finalizing 跳阶段语义 | 0 |

7 个新增 hook 在真实删除、enqueue、首轮 process_one、drain、submit_and_wait、remember、remember_partial、migration.apply 边界取证，不把整个测试函数当工具。drain 的原最多 80 次循环不变，其结束记录带实际处理调用数。最多 16 个自有 fixture、32 次 transport、32 个工具调用；不扩大业务并发。

竞争线程通过每个任务独立 `copy_context()` 传播原 case/cid/turn/job/request_key，barrier、真实独立 SQL 连接和原断言不变。三个验收断言实际检查调用计数、原 SQL owner/turn/cid、原请求键唯一性和真实提交/查询命令身份；不是固定写入“无重复”。新增测试只读 SQL 沿 `media_jobs.id` 与 `provider_attempts(job_id,request_key)` 唯一键，最多 2 行，无 JOIN。原迁移测试的历史计数/索引变更仅作用于本次随机测试库。

`assertLogs` 原先会临时替换所有 handler；本次保留其原断言，同时在发出时将同一个 LogRecord 送至既有 handler，使外层实际采集原 JSON 行。没有事后重造事件或回显 TimeoutExpired 的 argv/output。已明确失租的 fixture 仅在原 persist_receipt 调用中绑定注入类别，原异常仍抛出；拒绝 fixture 增补安全原因文字，原错误码与断言不变。政策严格区分原 provider 行的 `result_count=0` 和工具实际返回字典的 `result_count=1`。

## 隔离执行与结果

使用固定 `127.0.0.1:13307` 本机测试 MySQL、随机 `xiaobai_claim_check_provider_delete_*` 数据库与单元私有 DATA/TMPDIR。凭据只从既有测试管理员配置读取；不继承云/生产 provider/BOSS key。运行前检查未创建的 sentinel 数据库，测试结束沿原 cleanup 删除准确自有数据库。供应商是测试原 Python callable，没有云请求，也没有线上业务写入。

实际外层入口：

```sh
.venv/bin/python .data/source-migration/v6-provider-deletion-process/run.py attempt-04
```

该目录已存在，命令拒绝覆盖；后续执行必须使用新的私有输出身份。私有 runner 复用默认 RawEvidence、1 MiB 输出硬上限、300 秒超时以及真实 unittest callback，不从 suite 退出码猜 selector 通过。它不启动 r3 批次，不改 r3 绑定或历史证据。

最终结果：**8/8 business passed，8/8 process passed，9.226 秒，36 个精确预期错误，106 条工具事件**。独立重读 145663 字节原始输出，171 条采集记录的原行 SHA 全部匹配；所有错误都有原 case/job/injection 身份，测试敏感标记未出现在原输出中。

- 报告：`.data/source-migration/v6-provider-deletion-process/attempt-04/process.json`
- 报告 SHA256：`624e12a729c8135eabb4f2a27c430853f525c8e2a9cf0c5baf4d8ce952c83303`
- 原字节 SHA256：`a62746d510e53c7b8cd068ed90e8eda3eeae5d5bf86ffbd0cfe26bdf2fd3a744`
- 独立核验：同目录 `independent-audit.json`，包含文件 SHA、原字节路径、完整性与逐项核验结果。

attempt-01 的三个新增 helper 断言/分类问题原报告完整保留：漂移异常文本匹配过窄、真实提交数误计为 4（实际为 3）、finalizing 夹具直接进入末阶段却误断言此前任务清理已发生。均按原测试语义修正，未放宽原业务断言。attempt-02 的 8/8 通过报告也保留；attempt-03 进一步记录最初并发 process_one，验证实际查询 task/project 并加硬边界；attempt-04 增加单实例共同 RLock，串行保护 `_emit` 和 collector.feed（含日志 Capture），不持锁执行 SQL、transport 或 barrier，并再次通过全部 8 项。

本结果绑定验收时工作树候选，不冒称已部署版本。公共 manifest 注册、提交与部署由集成线程完成；旧 r3 报告不升级、不覆盖。这里只证明受控 provider 的真实 SQL/线程/错误协议，不证明云供应商可用性或十万用户容量。
