# DS Harness 同进程多会话验证

验证日期：2026-12-08。Python SDK 和原生 runtime 均为当前安装的 `0.2.1rc2`。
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

本次部署内容是验证脚本和结论；线上导演继续使用原有串行 Worker 实现。

官方参考（master 文档可能先于当前安装版本）：

- https://github.com/deepseek-ai/deepseek-harness/blob/master/python/sdk/README.md
- https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/sdk/server/README.md

官方 SDK 参考描述重叠调用的通知订阅隔离；server 参考的 Known Limitations 列明没有 per-session close 或 prompt-cancel wire 方法。以上实测结果针对当前实际安装版本。
