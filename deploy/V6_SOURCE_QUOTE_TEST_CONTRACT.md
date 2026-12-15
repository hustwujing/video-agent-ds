# 缺参考素材的报价测试契约

r8 unit 103 的 `SourcePlanTools.test_missing_source_is_rejected_before_paid_card_and_visible_in_read_view` 原期待 `ValueError` 和“缺少参考视频”。当前报价先执行真实 dry-run；其 `MISSING_LOCAL_ASSETS` 失败在 `Tools.quote` 即以结构化错误拒绝，早于审批创建。该行为符合[外部副作用规范](../docs/standards/05-external-effects.md)与[错误规范](../docs/standards/07-errors.md)，无需修改产品。

原 selector 改为严格断言 `OperationError` 的 `generation_quote_failed/generation_quote/none`、`retryable=false`，准确安全消息“无法报价：缺少必需参考素材（失败 1 项，阻塞 0 项）”，及指导“核对原依赖与当前方案后重新报价；尚未提交生成”。保留原审批表／媒体表零记录、缺参考视频视图和明确改成独立创作后缺项消失的断言；增加拒绝后 read view 仍显示原缺项。其他 selector、SQL 和产品文件不改。

普通离线验证 `tests/test_source_quote_error_contract.py` 复用现有本地编译夹具，通过真实 `init_run_plan` 声明参考视频要求，运行实际 CLI 和 `Tools.approval → quote`。它核对原 dry-run 失败码、准确公开错误、实际仅一次 dry-run、原 run_state 字节不变和拒绝前后视图；父进程 `db.tx/db.connect` 使用拒绝 spy，确认未进入授权 SQL。对象只在数据盘私有临时目录，不访问云或创建数据库。该组件验证不替代原 SQL selector 的实际回归。

```bash
TMPDIR="$PWD/.data/source-migration/v6-source-quote-contract/tmp" \
PYTHONPATH=.:tests:dsh-worker .venv/bin/python -m unittest tests.test_source_quote_error_contract -v
```

本轮 1 项通过。第一次离线夹具只修改编译后字段，未重建派生 summary，故在调用报价前的视图断言失败；已改为用真实编译入口声明原要求。两次原日志均保留，未放宽断言。r8 原真实失败也保留，不以本次普通测试改写业务或过程 verdict。

提交部署后，待主线程安排安全 SQL 窗口，精确回归原 selector：

```bash
PYTHONPATH=.:tests:dsh-worker .venv/bin/python tests/check_source_plan_tools.py \
  SourcePlanTools.test_missing_source_is_rejected_before_paid_card_and_visible_in_read_view
```

使用原自有隔离 MySQL 配置和统一过程 runner；本轮未执行此命令、未建删库、未调用供应商。新增普通测试不注册为新真机 Case，不修改 manifest 或公共预期错误策略。
