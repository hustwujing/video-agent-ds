# Mock 测试用途与发布证据审计

当前 Python 测试中 59 个文件使用 `patch/Mock`，共 153 个文本命中。这个数字不等于 153 条无效测试：其中一部分是在真实 MySQL／文件锁／进程上定向注入网络、磁盘、超时和迟到回执，这类仍有价值；但它们不得证明外部服务真实可用。

本轮调整：

- manifest 每条 Case 增加 `fidelity`：`end_to_end_no_mock`、`real_dependency`、`real_dependency_with_fault_injection`、`browser_contract`、`isolated_capacity`。
- 39 条端到端发布门禁不得引入 `patch/Mock`，由 `tests/test_real_machine_fidelity.py` 静态阻断。新增的 `live_browser_user_flow` 真实贯穿 Chromium→Nginx→API→MySQL/Redis→DSH；4 条 V3 导演扩展真实贯穿专用工具路由、媒体回排、Qwen 精确参考验收和专用剪辑接续，均不拦截业务入口。
- `tests/test_video_read_online.py` 和 `tests/test_cli_remote_environment.py` 保留为毫秒级回归；它们只证明命令构造／环境传递，对应可用性必须再由 `adapter_video_read_real`、`adapter_reference_discover_real`、`adapter_reference_analyze_real`、`user_corrupt_video` 证明。
- 浏览器脚本如果只替换 fetch／SSE，标记为 `browser_contract`；它们验证 DOM 与文案，不证明 API／DB／Worker 可用。
- 真实 DB 上的故障注入保留，因为稳定重现迟到回执、丢通知、磁盘满等稀有时序需要可控故障源；结论限于不变量，不写“线上依赖已验证”。

## 原清单中不能继续写成端到端的 Case

| 原 Case | Mock／替身边界 | 现在的定位 |
| --- | --- | --- |
| `RM-BROWSER-001~008` | Chromium 真实，但 `/api/**` 由 Playwright `route.fulfill` 提供 | `browser_contract`；只证明 DOM、文案、分页和 SSE 消费逻辑 |
| `RM-UX-001~005` | 同样以 `route.fulfill` 模拟会话、文件、上传错误和依赖恢复 | `browser_contract`；不证明 API、BOSS 或 Worker |
| `RM-HANDOFF-004`（已改造） | 原来 `material_cache.lease_package` 被 patch | 现在真实 PUT 两个同 slug 异类型包到 BOSS，经 SHA 校验、SQLite 缓存、下载解包和对话精确版本路由后读取角色包；恢复为 `real_dependency` |
| `RM-DEPENDENCY-001` | `shutil.disk_usage` 被 patch 为磁盘满 | `real_dependency_with_fault_injection`；证明错误边界，不证明真实磁盘故障 |
| `RM-RETRY-001` | `Tools._call=Mock(...)` | `real_dependency_with_fault_injection`；只证明无副作用改参包装器 |
| `RM-PRIORITY-003/004/007/013` | patch DB 或 Redis 连接为失败哨兵 | `real_dependency_with_fault_injection`；证明不回源和提交后不回滚 |
| `RM-PRIORITY-009` | Worker `process`、provider、sandbox 回收均被 patch | `real_dependency_with_fault_injection`；只证明优先标记的续期／终态清理 |

`RM-QUEUE-007/011` 虽使用 patch，但只将 heartbeat 周期缩短到测试可承受时间；MySQL 事务、线程、权威租约与投影租约均真实执行，仍定位为 `real_dependency`。`RM-MATERIAL-001` 只将 cache root 换成数据盘临时目录，损坏 SQLite 的隔离和重建是真实的，也保持 `real_dependency`。

清单外的 `tests/test_video_read_online.py` 原先 Mock 了 `stage_workspace`、附件查询和 `run_cli`，因此没有发现 BOSS 临时路径被 CLI 拒绝、参考任务凭证没传入、以及成功结果被 `OPERATIONS` 的 `KeyError` 误判三个问题。它现在只是快速构造回归；真实可用证据分别由 `adapter_video_read_real`、`adapter_reference_discover_real`、`adapter_reference_analyze_real`和 `user_corrupt_video` 提供。

以后删除 Mock 的优先级不按数量，而按越界程度：优先替换“Mock 掉整个下游却声称系统可用”的用例；保留纯函数分支和定向故障注入。每增加一个跨服务功能，必须同时增加一个不 Mock 该边界的发布 Case。
