# V6 原审批与图片依赖的五项过程补采

## 直连迁移后的验收入口

本页后续各节记录当时的五项历史证据。当前生成仅走直连，原命令行执行器的依赖测试包装已移除。原 Case ID 保留，旧报告不能证明新的直连链路已验收。

- [生成范围](../tests/check_generation_scope.py)和[采集包装](../tests/v6_scope_dependency_hooks.py)覆盖原审批失效、并发消费、剧本确认、队列拒绝回滚、伪造授权、原件释放和已受理任务的恢复。既有两个 409 及其他故障口径在[验收策略](../tests/v6_acceptance_policies.py)按原方法声明。视频查单以受控响应验证一次 POST 和一次原号 GET，改动方案后禁止新目标提交。
- [图片依赖](../tests/check_image_dependencies.py)独立采集真实事务和受控结果。直连拒绝动态未交付引用，子项需绑定可用的已交付原件再独立确认。验收以当前脚本、逐项日志和工具路径为准。
- [模型设置](../tests/check_generation_settings.py)使用真实授权和原冻结任务，重验新发前设置，原回执仍按原身份处理。运行[取消检查](../tests/check_controls.py)时由脚本新建并清理隔离库、Redis 和合成产物，覆盖取消与交付交错、终态重读和逐项积分结算。

## 历史补采

本次只补测试采集，不改变产品状态机、供应商提交、在线 SQL 或公共 collector。原 936 项回归及其 `needs_review` 报告保持不变；以下是新执行、独立归档的五项证据，不能据此批量升级其他用例。

## 执行边界

使用原 `ProviderDeletion` / `DiscoveryQueue` 夹具：每项建立随机命名的自有 MySQL 库并装载当前 schema，结束后清理该库。临时数据、图像和日志全部位于工作树私有目录。数据库地址或端口不是隔离证明，随机库及夹具限制才是；不连接业务库进行读写。

实际执行 SQL 事务、HTTP TestClient、文件锁、线程池和执行器。图片供应商命令与下载由原夹具受控替身处理；没有真实模型、云生成、沙箱或付费调用。五项中不需要 FFmpeg；这不是视频内容或外部供应商可用性验收。`direct_tools` 表示直接调用实际组件，不宣称自主 Agent 工具选择。

`tests/v6_scope_dependency_hooks.py` 通过已有 `DirectToolEvidence` 包装原调用，原测试业务断言均保留。日志与断言绑定实际会话、turn/job（适用时）、run 和 call_id。最终 SQL 校验只读取本用例自有记录：原 job 唯一键、provider job 键最多 4 行、审批/任务/turn 各最多 3/4/3 行、同会话 provider 存在性最多 1 行。超出期望数量会失败，不以截断结果证明无重复；这些只存在于隔离测试，未增加在线查询。

## 五项覆盖

| Case | 实际调用与原断言 | 新采集事实 |
| --- | --- | --- |
| `RM-NEXT-DEPENDENCIES-003` | 父图明确拒绝，成功兄弟图保留，子图 pending | 1 次执行；实际仅父/兄弟各提交 1 次；父账本 `rejected`，兄弟 completed，无子提交 |
| `RM-NEXT-DEPENDENCIES-005` | 父提交连接中断；重新执行只核对原账本 | 2 次执行仍只有 2 次原提交；父 `submitting` 原 request_key 不变，子仍 pending，兄弟 Take 保留 |
| `RM-NEXT-DEPENDENCIES-006` | 修复父图后子图使用新父结果，再执行无新增生成 | 2 次执行共 3 次提交；父 `old-parent` 和新 `parent` Take 均保留，原兄弟 Take 不变 |
| `RM-NEXT-SCOPE-001` | 不相关修改保留审批；相关修改失效；重复确认与伪造 stale pending 卡校验 | 3 次真实 scope.sync、4 次 HTTP 请求；状态 `[200,200,409,409]`；仅一个确认 turn、无新生成/供应商请求，审批原 scope/历史不丢 |
| `RM-NEXT-SCOPE-002` | 脚本确认前允许图片授权；并发相同审批仅消费一次 | 2 个真实线程提交返回同一 job；仅一个新增 image_generation 作业，consumed 绑定原 job/turn，零供应商请求 |

三个必需过程检查分别执行实际断言：调用路径/依赖阻塞、提交次数与唯一账本、原身份与 Take/审批历史。计数来自真实返回、夹具实际接收命令和 SQL 查询，不使用固定 `lambda: True`。调用摘要不将 `ok=false` 伪装为成功生成，原运行错误日志完整保留。

## 精确故障政策

该辅助文件导出 `POLICY` 和 `EXPECTED_ERRORS`，供统一 manifest 生成器按 selector 合入。没有改公共 manifest/runner/helper。

- 明确拒绝：原 `provider.submit.end/CONTENT_POLICY` 恰好 1 条。
- 提交未确认：原 `provider.submit.end/PROVIDER_CALL_FAILED` 与 `generation.image_worker_failed/WORKER_EXCEPTION` 各 1 条。
- 失效审批：两个真实 HTTP 409，各由原失效卡/注入 stale pending 卡引发；总计 2 条。
- 其余两项不允许过程错误。

provider 原日志缺少阶段/数值的部分使用真实执行段 `telemetry.bind(phase='image_execution', expected_count=len(targets), reason='owned_dependency_fixture')`；事件自己已有的字段保持优先。HTTP 仅第 3/4 次明确负向请求绑定 `approval_scope_fixture_rejected/approval` 与 `stale_scope_approval`，正常请求及其他请求不绑定错误分类；实际状态仍必须等于 409。分类来自隔离夹具上下文，不声称线上 API 原来已有该业务错误码。异常多出、状态不同、未知错误或缺少恢复断言仍不能通过。

## 本次证据

私有目录：`.data/source-migration/v6-scope-dependency-process/`。

- `recorded-manifest.json`：仅指定 5 个 selector，保留原 Case ID。
- `run_final_recorded.py`：调用原公共 `run_unit`，每套件 120 秒、1 MiB，串行执行。仅在私有采集对象中同时保存原始字节，不修改解析/判定。
- `check_generation_scope-recorded-process.json`：2 项业务与过程全部 passed，2.491 秒，36 条观察、2 条精确预期错误。
- `check_image_dependencies-recorded-process.json`：3 项业务与过程全部 passed，3.517 秒，58 条观察、3 条精确预期错误。
- 对应 `*-recorded.log` 原始字节 SHA 与 runner 完整来源 SHA 一致；第二个独立 `ProcessCollector` 从原字节重新读取，再次得到 5 项 passed，见 `*-recorded-independent.json`。
- 每项额外验证原断言 SHA 被改、源不完整、新增未声明错误三种反向回放，共 15 项均拒绝通过；新增错误全部判 failed。没有重跑云任务。
- `final-summary.json` 固定上述结果、报告 SHA、源码/公共采集器 SHA。

原始 scope 日志 SHA：`ef381271bf5b33d08e8b694fbe9258548a979133f680969130aad9576c027594`。原始依赖日志 SHA：`236765e4bb9c7b87925bae457f262c35083220cb8b287b9b8255035d5bded645`。

调试失败证据没有删除：`first.log` 记录新 hook 错用列名 `row_id`（实际 `pk_id`）和拒绝状态拼为 `failed`（实际 `rejected`）；首次独立 scope 报告与 `scope-diagnostic.log` 记录新 hook 对空 tuple/list 比较错误。三处均仅修辅助采集断言，未改产品和原业务断言。早期 `second.log` / `*-final-process.json` 与最终双 collector 原字节报告分开保留。

复现五项业务/采集调用（先以安全方式加载私有测试管理凭证，使用原随机库夹具，并将 DATA/TMPDIR 指向新的自有目录）：

```bash
PYTHONPATH=.:tests:dsh-worker .venv/bin/python -m unittest -v \
  check_image_dependencies.ImageDependencies.test_failed_parent_keeps_successful_sibling_and_blocks_child \
  check_image_dependencies.ImageDependencies.test_unknown_parent_keeps_original_ledger_and_blocks_child \
  check_image_dependencies.ImageDependencies.test_repair_waits_for_new_parent_take_and_preserves_old_take \
  check_generation_scope.GenerationScope.test_per_target_invalidation_preserves_original_approval_history \
  check_generation_scope.GenerationScope.test_image_before_script_consent_and_duplicate_concurrent_submit_consumes_once
```

正式过程门禁需使用上述精确 policy；仅退出码 0 不算过程通过。私有 runner 使用独占 `open('x')` 保存证据，重新执行必须选择新输出目录，不能覆盖原报告。根线程统一合入 manifest、提交和部署；本次子任务未执行提交、部署、生产写入或服务操作。
