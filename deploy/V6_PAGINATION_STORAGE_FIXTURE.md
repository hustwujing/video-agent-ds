# 分页 SQL 夹具的存储隔离

`RM-PAGE-001` 的 r8 原执行在 API startup 因缺少 `XIAOBAI_S3_BUCKET` 失败。原失败报告保留。本修复只改变 `tests/run_pagination_check.py` 的测试环境，不修改 API、对象存储、分布式存储门禁或 `tests/check_pagination.py` 的任何分页与负向断言。

夹具进入原 Redis／数据库／API 模块导入之前，设置独立 S3/BOS 测试 bucket、loopback endpoint 和无效测试凭据；BOS public endpoint 保持产品要求的 HTTPS origin。清除继承的 AWS/S3/BOS 可选配置，禁用 metadata、共享配置与凭据文件，替换 boto3 默认 session；退出恢复原环境及原 session 对象。DB、Redis、数据盘约束等其他配置保持原值，不清空整个环境。

虚拟配置不是禁止访问的证据。已安装 botocore 的 `Endpoint.make_request` 与 `URLLib3Session.send` 两个真实请求边界均被测试侧拒绝并独立计数，跨线程计数使用短锁，不锁 SQL。原 API startup、refresh、shutdown、分页请求和自有资源清理都在此作用域内。任一计数非零必须失败，即使内部捕获了拒绝异常；正常业务 receipt 记录两个实际零计数。已有异常优先保留，附加有界计数，不记录请求正文、endpoint 参数或凭据。该夹具仅认证 SQL 分页，不认证 S3/BOSS 可用性。

原隔离库 SQL 文本、数量与索引访问不变。额外修复仅将 DB 环境变更包在恢复上下文，保证 DROP 抛错后仍关闭管理连接；若业务异常与清理异常同时发生，保留原异常并标注清理失败类型。DROP 结果未知不重试，不根据数据库名前缀清理其他库，清理失败不会输出通过。

## 验证与执行

本轮仅执行 7 项普通离线安全测试，无真实 SQL、Redis、HTTP 或云请求：

```bash
PYTHONPATH=.:tests:dsh-worker .venv/bin/python -m unittest tests.test_pagination_storage_fixture -v
```

覆盖恶意继承配置、原默认 session 恢复、真实安装 SDK 的 S3/BOS 请求与底层传输拒绝、吞异常后最终失败、原异常优先、原入口作用域与实际零计数、DB 环境及 DROP 失败后的连接关闭。SQL 方法仅使用不会连接数据库的替身；没有增加真机 manifest selector。原 `run_checks` 全部业务与负向断言未变。

主线程提交部署后，在独占的隔离 SQL/Redis 窗口，用新 revision 的统一 runner 精确回归原 `RM-PAGE-001`，继续采集原过程证据；不得用本轮离线测试替代真实 API startup 与 SQL 分页回归。原入口仍为：

```bash
PYTHONPATH=.:tests:dsh-worker .venv/bin/python tests/run_pagination_check.py
```

运行前须加载已核实的隔离数据库管理配置和自有数据盘目录，不能使用正式数据库实例的含糊别名。测试会按原协议创建并删除唯一自有库和 Redis 进程，本次未执行该命令。无产品配置更新、数据库迁移、服务重启或云任务需求。
