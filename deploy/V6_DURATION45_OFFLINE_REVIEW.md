# 原 45 秒视频证据离线分页复核

本专项只复核既有私有保全字节，不重新提交、查询供应商、访问线上 SQL、重新解码媒体或清理业务对象。原 `duration45.json`、inner/outer collection、claim、review 和失败历史均不修改。实现为 [专用脚本](../scripts/review_duration45_evidence.py)，组件验证为 [离线测试](../tests/test_duration45_evidence.py)；没有新增真机 Case 身份、manifest 或 expected-error 豁免。

## 输入与原失败原因

输入是受控保全目录的 `preservation.json`：逐文件实际大小、SHA256、原 device/inode/offset 与保存副本。脚本核对全部列出的文件摘要及原 collection 的四角色范围，然后复核四个原范围与 media 后继文件。原角色日志合计 2,547,274 字节、5,962 行，未耗尽 4 MiB 字节预算；原 inner 和 outer collection 均达 4,096 观察上限。media 原 inode 发生轮转，原 fd 的完整尾段不包含稍后的任务完成记录，故同时出现 `observation_count_limit` 与 `service_log_gap_or_limit`。

原 stdout 元数据为 24,977 字节、196 条，runner 宣称当时捕获完整，但只保存了 52 字节 `safe_output` 摘要。摘要不是原 stdout；其 SHA 不同，不能重建或近似接受。该缺口与服务日志能否补齐分别报告。

## 固定边界与恢复矩阵

- 最多 32 个归档文件、归档总计 64 MiB、单文件 8 MiB、JSON 4 MiB。普通文件校验包含 symlink/路径逃逸拒绝、读取前后 inode/大小/时间一致及二次摘要核对。
- 每页最多 512 行／512 KiB，复用**未修改**的 `ProcessCollector`。每文件最多 65,536 行，单行 16 KiB；错误详情最多 256 条，保留实际总数与超限缺口。原字节有固定文件上限，不把所有观察合并进超大的公共 collection。
- 每页保存原绝对偏移、长度、行数、SHA；错误保留公共 collector 的受控字段与原行 SHA。没有正文、供应商 URL、参数内容或模型私有信息进入报告。
- 原后继日志中 `ts > suite.finished_epoch` 的行单独记录偏移、字节数、SHA 和时间，不进入工具／生命周期／错误结论。本次恰为 4 行、707 字节。无合法时间的补充记录不静默排除，记身份窗口缺口。
- 原日志中的任何实际错误均不能按不同 cid 免除；无预先声明的错误策略或可信 foreign 归属清单。本脚本发现错误即失败，后续成功不擦除。

| 状态 | 离线行为 | 禁止推断 |
| --- | --- | --- |
| 摘要、范围或文件读取期发生变化 | 拒绝复核，非零退出，不写成功报告 | 原字节已完整 |
| 半行、畸形、超限、补充时间缺失 | 保留错误／缺口 | 省略部分等于零错误 |
| 原请求键、供应商 task 或 job 的绑定改变／重复提交 | 实际断言失败 | 最终成片可覆盖副作用错误 |
| 原字节范围内生命周期及单次 wire 成立 | 写独立的有限范围断言 | 全部进程日志已完整或媒体已再次验证 |
| stdout 缺失／轮转链无独立原子清单 | `needs_review` | 按相邻时间猜测无遗漏轮转 |
| 已有原断言为 `not_checked` | 原状态保留，新的离线断言独立记录 | 回填原执行断言为 passed |

## 执行与实际结论

在仓库工作树运行，输出必须为新的私有文件且位于输入保全目录之外：

```bash
PYTHONPATH=.:tests .venv/bin/python scripts/review_duration45_evidence.py \
  --preserved .data/source-migration/v6-duration45-preserved-20261216T002345-93fa32b9 \
  --output .data/source-migration/duration45-offline-review-delivery.json
```

退出码 0 表示完整复核通过、1 表示观察到失败、2 表示证据仍待核查；异常拒绝输入也是非零退出。不能把 exit 2 改成成功，不能覆盖已有输出。

2026-12-16 实际复核：完整验证保全 registry 中 15,531,002 字节；四角色原范围加 media 后继共 3,221,971 字节。排除 suite 后 707 字节，加入原 7 条工具／断言记录 2,188 字节后，扫描 3,223,452 字节／7,457 条／17 页。保全范围内未观察到错误；这不是完整 stdout 或全系统零错误结论。

7 项实际离线断言成立：轮转边界候选一致；原 job 开始及唯一完成记录存在；准确原请求的一次 45 秒 wire；两对工具原调用与 claim 引用一致；inner/outer 原范围及 3 条原断言引用一致；原业务记录与 lookup receipt 摘要一致；两个媒体 Worker 原前后快照一致。原 job 共有 355 次领取，355 次查询开始／结束数量相符，一次生成调用、一次受理、一次 completed 结束。此检查没有逐轮身份／顺序配对，不能称为 355 轮严格配对证明；355 次轮询不等于 355 次生成。原业务 full decode／cleanup 证据仅交叉核对，本次没有重新执行这些动作。

最终仍为 **needs_review**：原 stdout 字节不可恢复、原 3 条运行时断言没有 passed、轮转链缺独立原子清单。轮转文件名 `.1`、前段至原 EOF、后段从零及 inode 变化只支持候选边界一致，不升级为完整链证明。独立报告保存原文件和当前实现 SHA，旧报告不变。

离线组件测试覆盖第 4,097 条之后的错误、foreign 错误不豁免、截止时间等值与超出、半行／畸形／超限、摘要篡改与路径逃逸、重复提交／身份改变、原工具引用、缺口保持及输入不变。SQL/Redis/供应商调用均为零；没有在线任务、队列、配置或容量执行路径变化，不冒称十万到达容量验证。

最终根复核报告为私有 `.data/source-migration/duration45-offline-review-root-final.json`，SHA256 `2a01d8598d535658b7c87c26a9a000657f6c4cb037f0ff30ff90bd799134618c`，退出码 2 与 needs_review 一致。9 项离线组件测试通过；命令摘要使用实际错误总数，不能把受限详情条数冒充总数。
