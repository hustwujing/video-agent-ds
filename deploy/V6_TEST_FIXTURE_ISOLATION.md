# 优先级 Redis 与活动测试入口隔离

本次仅修改测试设施，不改变业务实现、SQL、manifest、任务断言或生产配置。

`tests/check_priority_dispatch.py` 原先仅凭 PING 将随机端口上的 Redis 当作自有进程。现在启动独立 loopback Redis 后，检查所持子进程仍运行，并将 `INFO server.process_id` 与该 Popen PID 精确比较；端口碰撞或进程退出直接拒绝进入测试。连接及读取超时各 0.5 秒，ready 循环期限 5 秒；服务禁用持久化，限制 64 MiB/noeviction，目录使用本次临时目录，测试明确使用非 cluster 模式和原逐测试随机前缀。

所有资源通过 unittest `addClassCleanup` 按逆序回收，包含 setUpClass 失败路径：关闭客户端、仅终止所持子进程、删除自有临时目录、恢复环境。TERM 等待 5 秒仍未退出才 KILL，再等 5 秒；不向端口上的 Redis 发送 SHUTDOWN，不按端口寻找或终止进程。

两个既有 TestClient 用例会执行 API 的对象存储配置检查，但没有对象读写业务。夹具显式提供本用例的非生产 bucket、loopback 端点及占位凭据并禁用实例元数据取密钥；同时在 botocore HTTP 请求边界设置阻断 spy，任何对象存储请求立即失败，每个用例清理再断言调用次数为零。该 spy 不伪造存储成功；未来若用例需要对象读写，应另引入真实自有 loopback 存储夹具，不能移除检查后使用生产存储。

`tests/check_task_activity_sql.py` 通过模块 `load_tests` 仅装载 `ActivitySQL.__dict__` 中声明的四个测试方法。父类 `DistributedHandoffs` 的数据库初始化、每测试 setup、清理及原继承关系不变；直接脚本入口和模块发现不再顺带执行父类的五个独立 Case。manifest 原四个 selector 和所有测试断言不变；父类 Case 仍由其自己的入口执行。

私有定向证据在 `.data/source-migration/v6-test-isolation-fixes/`：

- `verify_lifecycle.py` / `lifecycle.log`：两个真实本地 Redis 的 PID 不匹配拒绝；实际端口已被占用时新启动失败，class cleanup 回收失败子进程而既有 Redis 仍响应；正常退出恢复环境和目录；真实 TCP 拒绝触发 ready 期限；真实忽略 TERM 的自有子进程触发 KILL 回收。端口碰撞场景只替换随机端口选择，Redis、Popen 和协议通信均为实际执行。
- `activity.log`：实际自有隔离 MySQL，准确运行四项并通过；没有运行父类五项。
- `priority.log`：初轮 21 项中 19 项通过，两项因仅加载 MySQL 环境、缺少 API 必需的对象存储配置而在 startup 失败。原报告保留。
- `priority-http-final.log`：以受控 loopback 配置复测上述两项通过；随后将所需配置及零存储请求断言收进夹具，不能依赖操作者 shell 绕过全量入口的同一问题。
- `priority-final.log`：夹具完成后的原优先级完整回归 21 项通过（30.985 秒），每项对象存储请求次数均为零；保留真实诊断和已有子进程 PIPE ResourceWarning，不作为新的统一过程通过声明。
- `summary.json`：上述原日志字节数／SHA 和结果索引；AST 比较确认原 21＋4 个测试方法及全部断言未变。Python 编译、编码规范及 diff 检查通过。

上述测试只使用随机自有隔离 MySQL、独立 loopback Redis 与本地进程，没有云请求或生产业务写入。生命周期检查没有登记新 manifest Case，不用其通过结果填补既有过程 hook 的缺口；这不是生产容量认证。后续由主线程统一提交和同步测试文件，无需重启业务服务或迁移数据库。
