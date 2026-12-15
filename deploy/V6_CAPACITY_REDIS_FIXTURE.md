# 十万到达夹具的 Redis 归属

`tests/run_ultimate_100k.py` 使用本次随机 loopback 端口启动独立 Redis。就绪检查现在要求 PING 成功、`INFO server.process_id` 等于原 `Popen.pid`、进程在检查前后仍运行，以及 `INFO cluster.cluster_enabled=0`。同时显式给业务子进程配置 `XIAOBAI_REDIS_CLUSTER_MODE=0`，连接和读取均限 0.5 秒，启动观察为 10 秒总窗口。单次已发探针最多增加三个 socket 读取期限，不以假心跳无限延长窗口。

错误端点、缺失／错误 PID、集群模式或子进程退出均在创建 API 和负载进程之前拒绝。只读探针不向端点发 shutdown 或数据写入；清理仍只处理原 `Popen` 和原自有随机 SQL 库。报告保存实际 PID 和 standalone 状态。客户端在原 teardown 中关闭。

| 事实 | 处置 |
| --- | --- |
| 原 Redis 尚未就绪，连接／读取错误 | 在原 10 秒窗口内继续只读探针 |
| 其他进程抢占端口或 PID 不明 | 立即失败，不使用该端点，不终止它 |
| 原 Redis 已退出 | 立即失败，原入口执行 cleanup |
| 持续 false PING／读取超时 | 到期失败，不能进入 HTTP 压测 |
| 归属与 standalone 均确认 | 启动原 API／受控执行器及原负载 |

此修改仅测试设施，无产品 SQL、schema、运行配置或线上服务重启。100000 唯一 HTTP 到达、32 个负载进程、原到达窗口阈值、三任务完成与原等待用户补位、四页 Chromium、两个受控供应商请求均保持不变。不能把数据库十万条记录基准替代此 HTTP 验收。

普通组件验证为 `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=.:tests .venv/bin/python tests/test_ultimate_redis_fixture.py`，覆盖准确本地 Redis PID、外来 PID、缺失／非法字段、退出、集群模式、false PING 与 socket 超时。它不是新增真机 Case 或十万到达实跑；原 `RM-ULTIMATE-100K-001` 待提交后的冻结源通过统一 runner 执行，六源须独立复读，旧证据不覆盖。
