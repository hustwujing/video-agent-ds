# DS Harness 同进程多会话验证

历史验证日期：2026-12-08，使用 SDK/runtime `0.2.1rc2`。2026-12-15 升级至 `0.2.3a3` 的证据见 [升级记录](HARNESS_TEMPLATE_UPGRADE_20261215.md)。
复现：`TMPDIR=/data3/wujing02/updream-video-agent-ds/.data/tmp .venv/bin/python tests/check_dsh_multiplex.py --output .data/dsh-multiplex-check/result.json`。
TMPDIR 应使用绝对路径，并先创建目录。测试只访问本地模型桩，使用临时 Harness home、工作目录和测试专属进程，不调用付费模型或业务系统，不操作线上 Harness。

## 已验证的能力

| 项目 | 结果 |
| --- | --- |
| 单个原生 Harness PID 并发 4 个不同 sessionId | 模型桩同时收到 4 路请求；并非进程内串行排队 |
| 对话和通知隔离 | 首轮及后续轮次均只得到自身历史、回复及 sessionId 通知 |
| 工作目录隔离 | 各 Session 设置不同工作目录，4 路 bash pwd 均在对应目录运行 |
| 在线保存 | 不关闭共享进程，4 份 JSONL 均记录已完成的 turn/end |
| Python 会话句柄重建 | 同一存活进程中重新 start_session(原 ID) 后历史继续存在 |
| 恢复 | 新进程 resume_session 后，4 份历史及有效工作目录均恢复 |
| 模拟意外退出后的恢复 | 只终止测试专属原生 PID；新建 Harness 后可恢复已保存会话 |
| 单会话取消 / 关闭 | session/cancel、session/close 均返回未知 SDK runtime 方法 |
| SDK 自动重启 | 原生进程退出后再次 run 返回 TransportClosedError，不会自动拉起 |

测试先调用 start() 完成一次初始化，再从 4 个线程使用不同会话；不据此声称并发懒初始化也安全。
测试中共享进程生命周期、profile、provider、凭证仍为一份。不同工作目录不构成操作系统安全边界，原生文件或 shell 工具依旧能访问其权限范围内的其他目录。
本次使用本地 Anthropic SSE 格式模型桩验证协议、调度、工具目录及持久化，没有验证真实上游配额、长期负载、压缩或多租户权限隔离。
崩溃恢复只验证已保存的轮次，不承诺自动重放中断轮次。工具可能已产生副作用，中断后必须按任务回执和幂等键核对。

## 生产接入要求

1. 一个导演 Worker 可以管理一个长驻 Harness 和多个会话。Python 调度层按统一配置限制并发；同一会话轮次仍串行。
2. 正常结束或关闭某个会话时，保留共享进程。保存已完成轮次的日志和外部检查点，清理该会话的业务引用。
3. 业务关闭不等于释放原生 Agent。现有 SDK 没有真正的单会话取消和释放接口；必须补上会话级生命周期能力，才能在保持其他会话运行时释放资源。不能用删除 Python 句柄冒充原生关闭。
4. 应用层需要常驻进程监护：检测退出、同步且只启动一个替代进程、等待初始化完成，再按 sessionId 恢复检查点。旧进程的回调应通过进程代次隔离；失败重启需退避。SDK 自身不提供该监护。
5. 当前 Worker 的 Bridge.active、Relay.should_yield、进程级取消及每轮 runtime.stop()/close() 都绑定单个对话。共享改造必须一并改成会话路由、会话取消和会话保存，不能仅增加线程数。

## 应用层实现

`dsh-worker/lifecycle.mjs` 为固定的 SDK/runtime 0.2.3a3 加载应用扩展，提供 `xiaobai/session/cancel` 和 `xiaobai/session/close`。关闭时只取消目标 Agent、等待它空闲并 dispose 对应 handle，从 SDK 会话表移除。其他会话和共享进程保持运行。工具通过私有 Unix socket 按 sessionId 路由，不再共用单一 active 上下文。

每轮结束先释放该原生会话、等待日志落盘，再将检查点交给现有对象存储并提交 MySQL；最后清理该会话的临时目录。下一轮从已提交检查点恢复到新的工作目录。旧版检查点已通过兼容测试。

每个 Python Worker 启动 `CLUSTER_DSH_HARNESS_COUNT // DSH_WORKER_COUNT` 个长驻原生进程，所有同类服务使用完全相同的配置。余数暂不分配，总 Harness 数不能小于 Worker 数。各原生进程独立监护，`DSH_SUPERVISOR_SECONDS`（默认 2 秒）控制存活检查，启动失败退避至 `DSH_RESTART_MAX_SECONDS`（默认 30 秒）。崩溃后重新拉起并重新初始化，新任务从已提交检查点恢复；中断中的任务标记失败，不自动重放模型或已有副作用。进程代次隔离旧轮次的关闭操作，避免它们误关新进程。

本地导演并发为 `CLUSTER_DIRECTOR_CONCURRENCY // DSH_WORKER_COUNT`，同类型配置一致，无实例编号。例如总量 12、3 个 Worker，则各 4 轮；总量小于实例数时本地份额为 0。MySQL 原有租约和集群并发检查继续执行。

Harness 数和对话并发是独立预算。例如总 Harness 数 6、对话并发 12、Worker 数 3，则每个 Worker 有 2 个 Harness，最多 4 轮对话。内部按负载选择 Harness；单 Harness 会话槽向上取整，但 Worker 总槽数和 MySQL 集群上限共同约束，避免总量超额。单个 Harness 故障不会重启同 Worker 的其他 Harness。

扩展使用该固定版本的原生模块及内部布局，升级 SDK 前必须适配并重新跑生命周期回归。Python 启动时校验 SDK 和 runtime 版本，原生启动后校验扩展能力，校验失败不领取任务。原始 SDK 的限制仍如前述，应用扩展不写入第三方安装目录。

共享模式要求显式配置 `DEEPSEEK_BASE_URL`。原生扩展通过异步上下文向本机模型转发器标识会话；后台任务已受理时只结束目标会话的本轮，不干扰同进程其他请求。该标识不会转发到上游。

验证：`tests/check_shared_runtime.py` 覆盖四路工具隔离、单会话后台交接与取消、释放后恢复、旧检查点、进程故障后自动拉起；`tests/check_shared_director.py` 验证真实导演执行函数、进度事件和 SQL 检查点，并使用本地模型桩避免付费调用。

## 当前测试环境容量（2026-12-11）

测试环境部署 3 个配置完全相同的 DSH Worker，使用以下统一配置：

| 配置 | 集群值 | 每 Worker 分配 | 含义 |
| --- | ---: | ---: | --- |
| `DSH_WORKER_COUNT` | 3 | 1 个服务进程 | DSH Worker 总部署数 |
| `CLUSTER_DSH_HARNESS_COUNT` | 12 | 4 个原生 Harness | 常驻原生进程总预算 |
| `CLUSTER_DIRECTOR_CONCURRENCY` | 12 | 4 个导演槽 | 同时运行的导演 turn 总预算 |
| `DIRECTOR_OWNER_CONCURRENCY` | 2 | 集群统一判断 | 单账号同时运行的导演 turn 上限 |
| `QUEUE_OWNER_LIMIT` | 10 | 集群统一判断 | 单账号同类已受理排队／运行任务上限 |

Harness 数与导演槽数相等，因此每个 Harness 同时最多承载 1 个对话；不同 Worker 不使用实例编号或专属配置。若以后只增加导演槽而不增加 Harness，同一个 Harness 才会按前述公式并发多个不同会话。

官方参考（master 文档可能先于当前安装版本）：

- https://github.com/deepseek-ai/deepseek-harness/blob/master/python/sdk/README.md
- https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/sdk/server/README.md

官方 SDK 参考描述重叠调用的通知订阅隔离；server 参考的 Known Limitations 列明没有 per-session close 或 prompt-cancel wire 方法。以上实测结果针对当前实际安装版本。
