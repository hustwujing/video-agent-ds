# V6 十万到达与持续完成容量验收

本专项遵循[测试发布规范](../docs/standards/12-testing-release.md)、[任务扩展检查清单](../docs/checklists/task-extension.md)和[部署检查清单](../docs/checklists/deployment.md)。脚本为 [run_ultimate_100k.py](../tests/run_ultimate_100k.py)，精确预期故障声明为 [capacity_acceptance_policy.py](../tests/capacity_acceptance_policy.py)。全部数据库、Redis、入口、对象端点和工作进程归测试所有；禁止向生产导入、调用付费供应商或改动线上目录。

## 负载与结论边界

100000 个唯一账号/会话在约 7 秒窗口实际向 Nginx 发起 HTTP 请求，32 个负载进程；预检为 1000 请求和 4 个负载进程。两个相同配置的 API、三个导演槽位、集群准入上限 3、四个 Nginx Worker。浏览器检查等待/撤销草稿和三种已完成任务卡、刷新、原账号下载及内容 hash，共四页，不将其描述为十万个浏览器。

容量内实际经过 SQL/Redis 准入、turn/job 认领、三种受控执行（本地 CSV 沙箱进程、图片、视频）、原 provider attempt 身份、对象上传、终态与资源清理。图片/视频供应商由独立 HTTP 替身受控返回，本地产物由真实 ffmpeg 产生；不是生产模型、真实 DSH Agent、云沙箱或付费视频效果验收。首批三任务完成后，以被拒用户原 request_id 重试且正确获得已释放槽位；优先级与所有队列/资源计数回收均实际断言。不能声称十万任务均已生成完成。

## V5 同负载基线

在独立干净主仓 commit `51bf32557e540c76cfdf19ce933784ccb91ab001` 原样运行；执行前后 tracked 工作区均干净。基线没有改代码，私有结果在该主仓 `.data/source-migration/ultimate-v5-baseline/5411826d6ed1/report.json`。初次 V6 对照在迁移工作树 `.data/source-migration/ultimate-v6/17a391bcc3d2/report.json`。

| 指标 | V5 同负载 | 初次 V6 同负载 |
| --- | ---: | ---: |
| 实际 HTTP 请求 | 100000 | 100000 |
| 受理 202 / 反压 503 | 3 / 99997 | 3 / 99997 |
| 传输错误 | 0 | 0 |
| 总用时（含账号夹具） | 67.246 s | 65.160 s |
| 账号夹具用时 | 29.810 s | 29.298 s |
| 客户端到达窗口 | 6.992 s | 6.991 s |
| 入口到达窗口 | 6.992 s | 6.992 s |
| 完成 / 补位 | 3 / 1 | 3 / 1 |
| 唯一供应商提交 | 2 | 2 |
| 最终活动任务/资源计数 | 0 | 0 |

同机器单次样本仅说明该负载下无观测到业务容量退化，不能将约 2 秒差值宣称性能提升。初次 V6 尚无完整过程审查，不能以业务 PASS 替代后续完整 gate。

下表为采样到的角色进程树峰值；RSS 为 MiB，CPU 按单核百分比，FD 为各角色总和。不同列的峰值可能发生在不同时刻。

| 角色 | V5 RSS / CPU / FD | 初次 V6 RSS / CPU / FD |
| --- | ---: | ---: |
| API | 152.79 / 203.11 / 117 | 151.96 / 203.79 / 107 |
| 受控执行器 | 183.29 / 36.80 / 17 | 185.23 / 24.91 / 17 |
| Redis | 14.00 / 1.00 / 21 | 14.00 / 1.99 / 23 |
| Nginx | 135.00 / 111.10 / 324 | 134.97 / 105.36 / 311 |
| 负载进程 | 1349.44 / 363.65 / 295 | 1346.43 / 397.51 / 281 |
| Chromium | 480.98 / 0.00 / 166 | 374.09 / 67.67 / 131 |

独立 Redis 实际 used_memory 峰值 1.486 / 1.518 MiB。V5/V6 采样数 38/36，每秒采样可能错过短生命周期 CPU/SQL 峰值。共享 MySQL 的 Questions、Connections、锁、缓存等全局计数仅作环境上下文，不能归属为本次请求的 SQL 数。按隔离 schema 采样到的连接峰值为 0 不代表零 SQL；本专项未测每请求 SQL 往返预算。

## 真实过程与工具路径

三个子执行器使用统一 `DirectToolEvidence`，记录实际 workspace 发布、media.submit/claim、provider.submit_and_wait、本地进程、objects.put、media.finish 的调用与结果。每个子 Case 真实检查：路由次序；唯一原 provider request_key 与已完成回执；原 conversation/turn/job；唯一原 asset 的对象 hash/size。受控直接调用不能证明 Agent 自主选工具，策略明确 `agent_required=false`。

两个 API 在启动前绑定本次随机 execution_id，子执行器和父恢复断言沿用同一真实 ID，同时保留各自 conversation/turn/job/call_id。六个源（两个 API、三个执行器、父恢复断言）通过统一 FileLogCapture 独立读取；总量 4 MiB、最多 4096 条观测，包含文件身份、起止游标、摘要和完整性检查。源缺失、截断、变化、错误或不完整 claim 均不能通过。`process-collection.json`、`process-claim.json`、`process-evidence.json` 与六个原日志保存在本次私有目录。

聚合保持原字节 hash 和子工具引用，交由共同 `evaluate_collected` 审查。原始错误不能删除或重写；容量反压仅有预先声明的两类：

- 有界 `http.admission.rejected`，合法状态/原因计数总数一致且仅 503；1–99 个聚合事件。
- `admission.rejected` 的 dialogue / queue_count_or_age、total=limit=3，必须与同 trace_id + request_id 的已完整返回、未断开的 POST messages 503 一一配对。两条真实事件均计数，范围 2–2048；缺配对、歧义、未知状态或路由不放行。

每条允许错误必须引用真实三任务完成、原请求补位和资源回收的恢复断言。其他 404/500、CLI 失败、未解释异常均失败。脚本会在业务或过程 gate 不通过时非零退出；发布判断仍须同时要求 `status=passed`、`process_evidence.status=passed`、`release_ready=true`，外层还须重读六个真实源独立验证，不能只信父进程最终声明。

## 原失败保留与夹具修复

初次带 hook 的 1000 预检 `ultimate-v6-hook/35aee878f4d2` 业务通过、三个子工具审查通过，但发现四次浏览器读取不存在 run_state 的 404，整体未通过。修复未屏蔽浏览器读取：图片/视频夹具先建立当前 V6 state、真实 scope、ObjectStore 工作区快照、SQL workspace 投影与明确的隔离测试确认。严格 run-view 曾发现缺 shot_state，保留 `ultimate-v6-hook-fixed/e945eeafc0dc` 失败。

后续 `e23a6480cc86` 暴露精确会话视图缺 platform/shared_assets，四次 run-view 500；按真实材料打包、不可变版本发布和会话版本引用补齐，不放宽运行 loader。`e6671be23918` 的对象存储配置缺失、`70c3b1454317` 的测试公开端点非 HTTPS 配置错误亦保留。对象服务最终显式使用本地受控端点，公开 origin 为本地 HTTPS 声明，不接触真实 BOSS；无付费请求。

## 最终完整验收结果

修复后 1000 预检 `ultimate-v6-hook-fixed/828b202bd29d`：业务与完整 gate 均通过，36.522 秒；六源 144402 字节，156 个明确容量反压观测、38 个工具事件、其他错误 0。独立 runner 从原字节复核也通过，保留 `independent-process-review.json`。

最终十万请求位于 `.data/source-migration/ultimate-v6-final/a0c15f6fdf82/`：`report.json` 的业务、过程 gate 均 `passed`，`release_ready=true`。100000 请求全部收到 HTTP 响应，202=3、503=99997；三种任务完成、一个原等待用户补位、四页浏览器、两个唯一原供应商提交、最终活动资源 0。账号夹具 27.463 秒，总用时 68.866 秒；客户端/入口到达窗口 6.995 / 6.996 秒。

六源共 145980 字节，160 个预声明容量反压观测（78 对队列拒绝/503，加 4 个 API 聚合反压事件）、38 个工具事件，其他错误 0，缺失证据 0。`independent-process-audit.json` 由外层 runner 的 `verify_recorded_session` 从偏移 0 再读六个原文件产生，源 hash/bytes 与首轮完全一致，独立 gate 通过。该复核明确 `business_execution_verified=false`，表示它只重新审查过程，业务完成由同 nonce 原报告与实际执行断言证明，不伪装新跑一次业务。

| 最终 V6 角色 | 峰值 RSS MiB | 单核 CPU % | FD |
| --- | ---: | ---: | ---: |
| API | 170.66 | 204.33 | 114 |
| 受控执行器 | 208.28 | 36.83 | 21 |
| Redis | 14.00 | 1.00 | 21 |
| Nginx | 135.99 | 72.55 | 307 |
| 负载进程 | 1382.69 | 326.05 | 275 |
| Chromium | 454.39 | 63.68 | 171 |

最终版本较 V5 基线额外建立真实计划、两个精确基础包及六源观测，API/执行器内存相应增加；因此最终 68.866 与 V5 67.246 秒不能作为纯算法耗时比较。相同十万到达负载仍全部响应、容量内任务持续完成、无资源泄漏且实际完整过程通过。此前同夹具 67.246 / 65.160 秒只作基线对照，未完整审查的初次 V6 不计为额外完整通过 Case。

独立复核无需启动服务或重跑生成，必须读取本次确切六文件顺序，不能仅信报告结论：

```python
import json
from pathlib import Path
from scripts.run_real_machine_cases import verify_recorded_session
from capacity_acceptance_policy import CAPACITY_POLICY  # PYTHONPATH=.:tests

root = Path('.data/source-migration/ultimate-v6-final').resolve()
nonce = 'a0c15f6fdf82'
session = root / nonce
report = json.loads((session / 'report.json').read_text())
claim = json.loads((session / 'process-claim.json').read_text())
review = verify_recorded_session(
    {'selector': 'ultimate_100k_arrival_turnover', 'acceptance_policy': CAPACITY_POLICY},
    claim, report['process_log_paths'], owned_root=root, execution_id=nonce)
assert review['acceptance']['status'] == 'passed'
```

本专项不证明供应商真实付费吞吐、Agent 自主工具选择或全部 V6 真机集合已通过；这些仍由各专项真实 Case 完成。最终部署由根任务统一提交、推送和验证，本子任务未触发任何生产写入或发布。

## 重跑方式

仅在隔离工作树运行，下列环境不输出凭证。基线在主仓执行同命令而不带新代码；首次 V6 基线完成后只复测实际变更，不反复重跑基线。

```bash
set -a
source /data/wujing02/updream-video-agent-ds/.data/mysql.env
set +a
NODE_PATH=/data3/wujing02/updream-video-agent-ds/.data/browser-test/node_modules \
XIAOBAI_DB_HOST=127.0.0.1 XIAOBAI_DB_PORT=13307 XIAOBAI_REDIS_URL='' \
XIAOBAI_AUDIT_OUTPUT="$PWD/.data/source-migration/ultimate-v6-final" \
PYTHONPATH=.:tests .venv/bin/python tests/run_ultimate_100k.py --preflight
```

预检业务与过程 gate 均通过后，去掉 `--preflight` 执行最终十万请求。脚本只删除带专属随机前缀的自有 schema、回收自有进程；私有日志、失败报告与夹具保留，不提交 `.data/`。


## 当前发布候选复核（2026-12-15）

本轮在迁移工作树执行原 `run_ultimate_100k.py`，没有缩减 100000 到达人数、修改测试阈值或重跑失败。私有目录为 `.data/source-migration/ultimate-v6-release/99a2af603f8c/`。安全预检确认 MySQL 强制 `127.0.0.1:13307`，只创建及清理本次 `xiaobai_claim_check_ultimate_` 随机库；结束后外层只读复核该库已移除。Redis、两个 API、Nginx、对象与供应商 HTTP 端点均由本次测试创建并绑定 loopback，子服务只继承环境白名单和测试配置；没有云调用或生产写入。浏览器依赖通过线上只读 `NODE_PATH` 使用，不修改其文件。

配置保持两个相同 API、三个导演/执行槽位、集群 dialogue 准入上限 3、四个 Nginx Worker（各 65536 connections）、32 个负载进程；其余预算沿现有脚本和 runtime 默认值。运行前后的 544 个候选源码文件哈希完全一致（`source-before.json`、`source-after.json`、`source-delta.json`）；覆盖 API、共享协议、Worker、沙箱、前端、脚本、测试、源核心及网关目录。HEAD 为 `bd695421b99bf0a7a7a867eb21701185976fca56`，但执行的是含未提交迁移修改的候选工作树，**不是该 commit 的干净构建或最终部署 commit 验收**。源码快照 SHA-256：`0371bad3691920398ad68166b7c7566391e508e849cbbad6b1cab9be07d51f6a`。

| 指标 | V5 同负载基线 | 当前 V6 候选 |
| --- | ---: | ---: |
| 实际唯一 HTTP 到达 | 100000 | 100000 |
| 202 / 503 | 3 / 99997 | 3 / 99997 |
| 传输错误 | 0 | 0 |
| 总用时（含夹具） | 67.246 s | 64.029 s |
| 账号夹具 | 29.810 s | 26.786 s |
| 客户端 / 入口到达窗口 | 6.992 / 6.992 s | 6.992 / 6.992 s |
| 实际完成 / 原等待用户补位 | 3 / 1 | 3 / 1 |
| 唯一原供应商提交 | 2 | 2 |
| 清理后活动任务及资源计数 | 0 | 0 |

从 32 个负载产物独立计数得到 100000 个不同用户索引；100000 个响应及四页浏览器验收全部完成。当前样本与同负载 V5 均保持容量内完成、释放后补位、零传输错误和零资源残留；V6 增加了真实计划夹具与过程采集，且只有单次同机样本，不能把总时长差值声称为性能提升或长期公平性证明。

| 当前 V6 角色 | 峰值 RSS MiB | 单核 CPU % | FD |
| --- | ---: | ---: | ---: |
| API | 152.30 | 202.86 | 111 |
| 受控执行器 | 204.02 | 34.88 | 21 |
| Redis | 14.00 | 1.00 | 21 |
| Nginx | 135.04 | 77.54 | 291 |
| 负载进程 | 1381.49 | 323.16 | 287 |
| Chromium | 373.15 | 0.00 | 131 |

共 37 次资源采样，采集错误 0；独立 Redis used_memory 峰值 1.482 MiB，无淘汰、拒绝连接。Chromium 的 CPU 采样值 0 不代表实际未消耗 CPU；一秒采样可能遗漏短进程。共享 MySQL 全局计数不能归属本 Case，隔离库瞬时连接采样峰值 0 也不代表零 SQL。该测试不证明每请求 SQL 次数或新增研究/分镜/ASR 算法的全量重型吞吐，这些由专项预算和恢复测试补充。

业务 `status=passed`、过程 `status=passed`、`release_ready=true`。六个真实源共 145191 字节、38 个实际工具事件（19 对 start/end）；158 个精确预声明容量反压观测（77 对队列拒绝与 HTTP 503，加 4 个聚合反压事件），其他错误 0，缺失证据 0。外层 `verify_recorded_session` 从偏移 0 独立重读原六文件，源 SHA-256/字节数与首次采集一致，独立 gate 为 `passed`；`business_execution_verified=false` 如实表示这是过程重审，没有再次运行业务或生成。原有失败目录全部保留。

- 原报告 `report.json` SHA-256：`1aa50fccbcd8a24055d5ecfd0f006431d2fe95e2cd69df25bd1dd1d000f3a159`。
- 外层 `independent-process-audit.json` SHA-256：`43e0a17e22517d0313dcd09e4c5a8c0e0716d0614315e338154bca0a1d4f5866`。
- 外层环境、源快照、差异、计数与清理核对位于父目录 `environment.json`、`source-*.json`、`independent-summary.json`、`release-metrics.json`；执行原日志为 `execution.log`。

本次结论仅适用于该候选与明确的十万到达/三任务周转负载，不代表十万任务全部完成、十万浏览器、真实付费供应商吞吐、Agent 自主工具选择、所有 V6 真机 Case 或生产部署验收。未新增发布或提交操作。
