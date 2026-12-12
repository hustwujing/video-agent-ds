# 2026-12-12 全量真机 Case 回归报告

## 结论

该轮 manifest 共 181 条 Case，最终 **181/181 通过，failed/skipped/not_run 均为 0**。测试业务与测试框架版本为 `24970ba3c27cb42acf6d207eed0fb4e180e5c402`；后续新增 Case 以当前 manifest 和更新报告为准，本报告只记录该轮脱敏证据。

| 类型 | 数量 | 结果 |
| --- | ---: | ---: |
| `end_to_end_no_mock` | 35 | 35/35 |
| `real_dependency` | 112 | 112/112 |
| `real_dependency_with_fault_injection` | 20 | 20/20 |
| `browser_contract` | 13 | 13/13 |
| `isolated_capacity` | 1 | 1/1 |
| 总计 | 181 | 181/181 |

机器可读合并结果保存在 `.data/full-real-machine-final-20261212.json`。该文件包含181个 Case ID、selector、fidelity、最终状态和对应证据批次；不提交凭证、用户正文或原始日志。

## 执行过程

1. 初始普通批次使用 4 个并行 suite，选中 166 条，用时 1392.599 秒；147 条直接通过，19 条因 6 个 suite 退出非 0 而标记失败。
2. 按失败 selector 拆分根因，修复后立即提交、部署并回归，没有把 suite 级失败人工改成通过。
3. 回归通过：队列 28/28、final protocol 7/7、handoff 5/5、浏览器契约 8/8、10万结构基准 1/1。
4. 独占阶段通过：V3 无 Mock 阶段 10/10、DSH 三实例重启 1/1、generation Worker 受理后重启 1/1、edit Worker 沙箱中重启 1/1、终极十万 1/1。
5. 付费 Trouble Maker 批量 Case 暴露真实共享额度不足：两镜 accepted、一镜未受理。改为“批量额度边界”与“三镜逐镜成功”两条 Case，两者均通过，不把部分成功写成全部成功。

## 测试中发现并修复的问题

| 问题 | 影响 | 修复与回归 |
| --- | --- | --- |
| 终极 10 万误并入普通并行组 | 会与功能／付费 Case 抢 I/O | 增加 `--exclude-exclusive/--only-exclusive`，十万与付费全部 exclusive |
| 隔离队列测试继承 `XIAOBAI_SERVICE=api` | 12/16路测试连接被线上 API SQL 预算拒绝 | 隔离 suite 显式使用 test service；队列 28/28、10万结构 1/1 |
| 部署目录无 `.git` | handoff 和 migration Case在启动前失败 | 读取已同步的不可变 schema 文件；5/5、7/7 |
| 浏览器契约将 sample.mp4 链接到自身 | 8 条 Chromium Case未执行 | 仅在源和目标不同时建链；8/8 |
| 付费 Case 超时清理绕过产品删除保护 | accepted task_id 仍在上游时本地 job 被软删除 | 精确恢复原测试 job/引用/usage，继续查原 task_id；清理器现在对 running/accepted 必须 deferred |
| 付费 Case 20 分钟上限低于当日上游实际耗时 | 已受理任务被测试误判超时 | `XIAOBAI_REAL_PROVIDER_TIMEOUT`，默认 2400 秒；超时也保留权威状态 |
| 付费 Case 并行冻结额度 | Trouble Maker 第三镜返回 `INSUFFICIENT_CREDIT` | 付费 Case 之间 exclusive；批量额度边界与逐镜正常链路分开验证 |
| 十万隔离 API 遗漏 S3 环境 | API 启动门禁拒绝节点本地对象存储 | 显式传递 `XIAOBAI_S3_*` 和 `AWS_*` |
| 十万脚本全局替换 URL 前缀 | 同时破坏 Nginx 文件路径 | 保留正式前缀，base URL、readiness、raw socket、日志解析和产物 URL 全部按前缀契约修正 |
| 十万 Chromium 依赖终端偶然注入 NODE_PATH/CHROME_PATH | 等待页和结果页无法启动 | Case 自带可覆盖的默认路径 |

对应修复提交：`9635301`、`82b46e0`、`f048c46`、`8bb98dd`、`32e815b`、`54198ac`、`7cd19a0`、`dadfcfa`、`d73a08b`、`24970ba`。

## 容量结果

### 10 万结构基准

- 各 100,000 条：turns、media jobs/queue、events、materials/search documents、SSE connections。
- 16 个真实连接并发领取：16/16 成功，16 个唯一会话。
- director claim P50/P95/max：6.028 / 7.216 / 10.519 ms。
- media claim P50/P95/max：5.212 / 7.012 / 8.465 ms。
- 99,000 深游标 event P95 0.987 ms，material P95 0.284 ms。

### 终极 10 万到达

- 新隔离 MySQL DB、Redis、2 API、4 Nginx worker、3 executor、32 个负载进程。
- 100,000 个唯一 HTTP 身份在 6.991 秒客户端窗口／6.992 秒 ingress 窗口到达。
- 202: 3；503: 99,997；传输错误: 0。
- sandbox/image/video 三个受理任务完成，资源释放后下一个高优用户进入。
- 4 个 Chromium 页面验证等待草稿、取消等待、任务卡恢复、产物下载和刷新。
- Redis evicted keys 0；清理后 active turn/队列/资源计数 0。
- 宿主 CPU 峰值 14.36%；最低可用内存 800,975,253,504 bytes；MySQL 探针峰值 1.663 ms。

## 付费／外部结果

- generation Worker 受理后双实例重启：原 task_id `25526069-8f79-580c-8bdc-e84d748ffbba`完成，无重投。
- edit Worker 沙箱执行中重启：1 个 allocation，revision/execution revision 0/0，成功清理。
- Trouble Maker 批量额度边界：两个 accepted task完成，一个因额度拒绝且无 task_id，已完成产物均保留可播。
- Trouble Maker 三镜逐镜：3 个 job、3 个唯一 provider task、shot_01/05/10 全部完成并可播。

## 资源清理

最终检查：测试账号 0、测试对话活动项 0、queued/running turn 0、queued/running media job 0、活动素材引用 0、活动 sandbox allocation 0、隔离测试数据库残留 0。已接受的上游任务全部对账到终态后才清理本地测试数据。
