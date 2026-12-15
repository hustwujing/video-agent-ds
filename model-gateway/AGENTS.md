# 模型网关开发约束

本文件适用于 `model-gateway/`。先读[根约束](../AGENTS.md)与[统一规范](../docs/CODING_STANDARDS.md)，重点参考[安全](../docs/standards/11-security.md)、[外部副作用](../docs/standards/05-external-effects.md)、[配置预算](../docs/standards/06-configuration-capacity.md)。

## 职责与入口

- [main.py](main.py) 验证能力、预留预算、转发模型流并结算；[start](start) 启动服务。
- 能力签发与撤销在 [shared/sandbox_authority.py](../shared/sandbox_authority.py)；网关仅提供模型通道，不授予文件、对象存储或数据库访问能力。

## 必守协议

- 请求校验 job/execution/capability hash/harness/model/过期；路由与模型严格按授权范围，不能信任沙箱传来的任意上游地址或模型名。
- 请求数和 token 在原行锁事务预留；远端流转发在事务外，正文、输出、流缓冲和超时均有边界。
- token 账本属于同一 job，跨用户修订累计；授权与结果写入另做修订和执行身份校验。旧合法请求的原预留结算不能机械改成“必须是当前 execution”。
- 只用可信 usage/终止信息结算，流中断或用量未知保持保守；不能把不确定调用当作零消耗，也不能自动重放可能扣费的请求。
- 上游密钥只留宿主；日志不记录 capability、提示词正文、Cookie、签名地址或上游密钥。

## 验证与排障

- 运行[沙箱安全测试](../tests/test_sandbox_security.py)和[协议控制检查](../tests/check_controls.py)中相应网关用例；先核对检查脚本的数据库／环境前提。
- 覆盖无效／过期／已撤销能力、模型越界、并发预算、流中断与跨修订结算；本地上游替身优先，不为验证鉴权发真实模型请求。
- 排障按 HTTP 错误码、job/execution、授权期限、requests_left/tokens_left 和上游终止信息定位；余额异常先核对预留与原回执，不直接给当前任务清零或补满。

原请求账本、未知阻断、总墙钟、双进程准入及迁移恢复遵守[模型生命周期](../deploy/MODEL_REQUEST_LIFECYCLE.md)；不得恢复只有内存/任务总预算的重试路径。
