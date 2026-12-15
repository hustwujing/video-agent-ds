# 活动快照与鉴权测试的 Redis 归属和失败清理

`tests/check_activity_refresh.py` 与 `tests/check_auth_reasons.py` 原先仅凭 PING 接受随机端口的 Redis，并依赖 `tearDownClass` 清理。端口被其他进程抢占时，PING 不能证明服务归属；Redis 初始化失败时，unittest 不调用 `tearDownClass`，已创建的测试库与子进程可能残留。

两夹具现在在父级隔离数据库初始化成功后立即登记其原清理函数，并在每次取得临时目录、Redis 子进程和客户端后分别登记 class cleanup。正常结束、测试失败和后续 `setUpClass` 失败均执行相同清理。父级 MySQL 初始化实现保持不变；本次不宣称修复父级初始化本身失败的其他路径。

Redis 仅监听随机 loopback 端口，关闭持久化，使用独占临时目录、64 MiB `noeviction` 限额。就绪检查同时要求子进程仍存活、PING 成功、`INFO server.process_id` 等于本次 `Popen.pid`，随后再次核对进程存活。等待采用 5 秒 deadline，单次 socket/connect 超时 0.5 秒。清理只终止持有的 Popen：TERM 后最多等待 5 秒，必要时 KILL 后最多再等 5 秒；不使用端口杀进程或 Redis SHUTDOWN。测试显式使用非 Cluster 模式和随机前缀，原 Cluster 专项仍按其独立夹具运行。

API 启动所需对象存储配置由夹具提供测试专属 bucket、loopback endpoint 和无效测试凭据，禁用 EC2 metadata 凭据探测。当前进程的对象 SDK 请求被拒绝且收尾断言零调用。原双 API 子进程继承相同 loopback 配置，仅执行原登录、消息、活动快照、历史和 SSE 测试；没有启动模型或媒体 Worker。该配置不提供对象存储成功替身。

验证保留了全部 18 个活动快照和 12 个鉴权测试方法，AST 比对确认原方法与断言没有修改。原套件在隔离 MySQL、实际 Redis、TestClient、实际三节点 Redis Cluster 和双 API 子进程上运行：30 项通过，耗时 8.049 秒。此次没有修改生产实现、共享测试 helper、manifest 或服务配置。

独立生命周期验证对两个类分别检查正常结束、真实另一 Redis PID 拒绝、实际端口碰撞、测试正文失败、子进程回收、临时目录删除、准确隔离库删除以及环境还原。碰撞只控制测试选择的端口，真实 Redis/Popen/TCP 保持执行；外部监听者保持存活。私有证据在 `.data/source-migration/v6-state-auth-isolation/`，包括 `suites.log`、`lifecycle-final-v2.log`、原断言比对和摘要。

首版私有验证器（v1）先手工启动正常的 `ActivityRefresh` 夹具。该步骤确实完成了随机隔离库创建和 schema 初始化，随后启动 Redis。后续验证器断言异常跳过了末尾的基类清理；初始库名没有持久保存，因此这个已创建的库没有被本次清理，当前是否仍存在也未查询。不能将它解释为“连接失败所以未建库”，也不能按前缀或时间猜测名字后删除。

另一个 `Collision` 子夹具的失败发生在不同阶段：v1 的选端口注入误拦了该子夹具的父 MySQL 连接，连接建立前即失败，未执行该子夹具的 `CREATE DATABASE`。原 `lifecycle.log` 只保存验证器断言失败，不含内部异常 locals；上述阶段区分依据原验证器执行顺序和实际连接实现，详见私有 `initial-resource-review.json`。首轮已知 Redis PID 按准确进程与工作树下独占目录核对后终止，并确认该进程消失。没有清理其他进程或猜测数据库归属。

验证器现已将注入限制在选端口调用，先登记资源身份，并以 `try/finally` 清理。修正后的两个类均验证了准确库名对应的删除及进程回收。v1 失败与未清理库的身份缺口继续保留，不被后续通过结果覆盖；它不是原 30 项套件的业务失败。

本报告只说明隔离夹具生命周期与原业务回归，不新增统一过程通过声明，不证明真实云依赖可用或十万并发容量。提交与部署由主线程统一完成。
