# V6 普通隔离回归入口与历史证据保护

本次仅修测试入口，不改产品、公共 manifest、验收 policy 或断言。完整非付费集合仍由独立外层 runner 按 selector 判定；业务结果与过程通过分别统计。

## 三个入口

- `scripts/run_real_browser_suites.sh` 每次创建 `.data/browser-suite/run-XXXXXXXX/`，日志写入该新目录。原 `.data/browser-suite/server.log` 与 `.data/sample.mp4` 均不覆盖。原 11 个脚本按原顺序执行，工作目录是自有 fixture；其中 `frontend` 和 `.data/sample.mp4` 只读链接到原前端和明确测试样本。每个真实 Node 子进程完成后输出准确脚本 selector 与实际成功／失败结果；失败保留退出码并停止。
- `scripts/run_real_browser_expansion.sh` 同样使用 `.data/browser-expansion/run-XXXXXXXX/`。五项原断言后已有 `REAL_CASE <selector> PASS` 检查点，入口保留原行并仅将五个准确身份投影为业务 JSON。未观察到的 selector 不补成功；pipefail 保留 Node 错误，不能用其他项成功覆盖。
- `tests/run_pagination_check.py` 在原建库、断言、回滚、数据库删除和自有 Redis 回收全部完成后输出 `all_cursor_sql_collections` 成功。任何异常输出失败并原样重抛。原 `tests/check_pagination.py` 的遍历、权限、游标、五个准确负向请求及原 DirectToolEvidence 均未修改。

两个 shell 继续仅启动 loopback 静态服务；退出 trap 回收自身 PID。就绪检查耗尽后现在明确失败，不继续执行浏览器。私有 fixture 日志保留供审查，后续回收必须指向准确新目录，不能删除旧历史或共享样本。浏览器 API 仍为原受控 fixture，不代表生产 API／云模型可用性。

## 实际验证

当前候选只执行这三个相关入口，没有执行全量集合：

| 入口 | 真实业务结果 | 独立过程结果 | 时间 |
| --- | --- | --- | --- |
| 浏览器基础 11 项 | 11/11 selector true | 11 needs_review | 14.576 秒 |
| 浏览器扩展 5 项 | 5/5 selector true | 5 needs_review | 0.712 秒 |
| 分页 SQL 1 项 | 1/1 selector true | 1 passed | 2.152 秒 |

浏览器旧过程 hook 缺口仍保留，没有将业务 JSON 当作过程 claim。分页运行自有随机 MySQL 库、127.0.0.1:13307、自有 Redis 与本地 HTTP 对象 fixture，无生产 SQL／付费请求；原精确 3 次 422、2 次 404 断言及 policy 未放宽。分页首次执行被私有 adapter 错误传入 `runpy.run_path(alter_sys=True)` 挡在测试之前，原 failed 报告和 raw 已保留；删除不存在的关键字后只重跑分页。此诊断修正不涉及公共 runner 或产品。

原共享两个 server.log 和样本链接的 inode、mtime、size、SHA／链接目标前后相同。新增结果的严格业务复核直接读新 RawEvidence 中实际 selector 记录，不采用单 case 的 suite exit-code 兜底。

另有四项离线组件检查：正常完成、setup 失败、断言失败、清理失败，核对 selector 恰一次、失败不改为成功、原异常对象和 setup/cleanup 顺序保留。这些使用明确模拟依赖，仅验证输出适配层，不冒充真实 SQL 或浏览器执行。shell `bash -n`、Python 编译检查通过。

## 私有证据与批次交接

本轮私有证据目录 `.data/source-migration/v6-isolated-entry-check/`：

- `unit-005/process.json`、`unit-010/process.json`：原浏览器过程报告与原字节目录。
- `unit-006/process.json`：首次 adapter 失败，不能覆盖或删除。
- `pagination-fixed/unit-006/process.json`：分页修复后独立报告，SHA256 `a9fd28c453550364c16927425a971abefac739a1d39e673c8d22ae8d1658c1a5`。
- `summary.json`、`pagination-fixed/summary.json`：各实际 selector 与源 hash；`shared-before.json` 保留原共享文件摘要。
- `selector-component.json`：四项模拟依赖的适配器验证，单独标明范围。

私有批次 launcher 保留原 947 case / 119 units，不因为历史 needs_review 删项。此次解除的是三个入口的覆盖与 selector 阻断，不等于这 17 项全部通过过程门禁。最终提交后显式重新绑定 HEAD／源码 SHA；此前绑定不适用于新源码。全量是否执行由主线程按当前授权和实际验收状态推进，不能自动重提已有 45 秒原请求。

生产 SQL 文本、schema、索引、事务和容量配置均无变化。分页 SQL 只在既有隔离测试入口执行；没有新增业务数据库查询或线上写路径。

随后公共清单扩至 1026 case / 179 units。静态逐 JSON 核对原 1016 项完全相同；新增 Claude 本地原生协议 1 项与自有清理 9 项纳入普通隔离组，现为 957 case / 121 units，未在本次运行新增 10 项。新私有计划另存 `.data/source-migration/v6-full-plan-r2-1026/plan.json`，旧计划不覆盖；对应 launcher revision 2 为 14 批，三个入口 hold 已解除。最终提交后才能显式生成源码绑定，当前只有 pending 快照，不能启动全量。
