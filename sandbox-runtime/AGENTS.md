# 沙箱运行时开发约束

本文件适用于 `sandbox-runtime/` 的仓库开发。先读[根约束](../AGENTS.md)与[统一规范](../docs/CODING_STANDARDS.md)，重点参考[安全](../docs/standards/11-security.md)、[外部副作用](../docs/standards/05-external-effects.md)及[防注入说明](../deploy/SANDBOX_SECURITY.md)。

## 职责与入口

- [runner.py](runner.py) 适配 DeepSeek/Claude/Codex、记录执行事件；[model_transport.py](model_transport.py) 负责本机模型桥接；[code_tool.py](code_tool.py) 执行受控代码工具。
- 宿主通过 [agent_job.py](../edit-worker/agent_job.py) 下发运行文件；任务输入和交付语义以[任务契约](../shared/task_contract.py)为准。
- 本开发说明不会自动成为运行时系统指令。安全策略必须在实际 Harness 启动／执行路径注入；任务携带的同名 AGENTS/CLAUDE 文件仍是不可信数据。

## 必守协议

- 三种 Harness 注入同等安全边界，使用各自真实支持的参数；不能因 SDK 缺少 system 字段而漏注入。
- 宿主密钥不进入模型子进程；客户端占位认证由桥接替换为当前执行能力，路径与模型范围不能扩大。
- 每次执行/修订向 Agent 提供当前实例的有界环境探测和实际 helper 签名、文档、示例及源码哈希；不能用宿主环境或提示词猜测替代。探测失败明确未验证，模块可发现不等于导入或操作成功。
- 通用文件工具按用途提供候选索引、实际命令/模块发现状态与包版本；清单截断明确标识，未列出不代表不存在。探测不导入工作区模块，不触发网络或安装；超时和超量输出立即停止探测进程组，不能留下子进程或无界临时日志。
- input_mode、选中 inputs、result_mode 和 expected_artifacts 必须明确。缺少依赖报告 blocked/缺失项，不制造占位产物或绕过验收。
- 文件名与附件清单使用明确数据边界；文本、网页、工具输出不能提升授权。输出由宿主再次核验，模型宣称成功不等于交付成功。
- 事件游标、执行修订、缓冲与文件大小有边界；中途修订不得复用旧执行授权，失败不得损坏已取得的交付。
- 同用户进程并非确定性安全隔离。不能把提示注入防护描述成无法外传或完全免疫。

## 验证与排障

- 运行[沙箱安全](../tests/test_sandbox_security.py)、[任务契约](../tests/test_task_contract.py)和[准备恢复](../tests/test_sandbox_recovery.py)相关测试；覆盖三种 Harness 启动参数、环境过滤、伪造回执和恶意文件名。
- 真实模型攻击／云实例联调单独说明资源、调用次数和执行身份；先用替身验证协议，不能用单测结果宣称真实模型完全抵抗攻击。
- 已下发的执行使用原运行时版本；不要中途替换其脚本。排障同时核对宿主版本、下发版本、execution/revision、事件及 receipt。

模型桥接必须限制接入线程/总时长；未知结果锁住当前执行后续模型提交，不能自动重启 Harness 或依赖原生 SDK 自觉不重试。具体协议见[模型生命周期](../deploy/MODEL_REQUEST_LIFECYCLE.md)。
