# 6. 配置、容量与资源预算

## 单一来源

- 所有数值控制项定义在 `shared/runtime_config.py`：名称、默认值、类型、最小值、最大值和英文说明必须同时存在。
- 中文含义维护在 `scripts/render_config_reference.py`，生成 `deploy/CONFIGURATION.md`；示例由 `python -m shared.runtime_config --example` 生成。
- 服务地址、模型名、凭证文件、Cookie 和入口路径等非数值配置记录在 `deploy/SERVICE_CONFIGURATION.md`。
- 新配置必须加入启动校验和测试；不得只在某个模块 `os.getenv(..., 魔法默认值)`。

## 命名与单位

- 环境变量统一 `XIAOBAI_` 前缀，代码注册名不带前缀。
- 时间后缀明确 `_SECONDS` 或 `_MS`；字节使用 `_BYTES`；次数/数量使用 `_LIMIT/_COUNT/_RETRIES`。
- `CLUSTER_` 表示集群总预算；`*_WORKER_COUNT`/`*_INSTANCE_COUNT` 表示同类型部署数或进程总数，文档必须写清。
- 同名“并发”和“速率”不能混用：RPS 控制开始速度，concurrency 控制同时占用，queue limit 控制已受理积压。
- 0 是否表示禁用必须显式定义；禁止在不同模块解释成不同含义。

## 同配置和份额

- 同类型实例的配置文件必须完全相同，不能人工写本实例份额。
- 使用 `share/allocation` 将集群整数预算除以部署数并向下取整；余数保留，不按实例编号分配。
- 部署数增加不会自动增加集群总预算。扩容前先确定是增加副本还是提高业务容量。
- 本地份额可以为 0；服务必须安全保持 standby，而不是偷偷提升为 1。
- 随机 lease/node token 不是实例配置，不影响份额。

## 预算维度

每项功能至少评估以下资源中实际使用的部分：

- HTTP 请求速率、普通/控制预留并发、慢文件响应连接。
- API MySQL 连接总量和控制预留。
- SSE 集群、账号、对话和本地连接额度及握手速率。
- 对话/生成/剪辑队列数量、账号额度、最大等待时间。
- 导演集群并发、账号并发、Worker 数、Harness 数。
- 媒体 admission/poll 线程、沙箱全局容量、生成上游在途和 RPM。
- 请求体、附件、CLI 输出、事件日志、模型输入输出 token/字节。
- 本地/全机素材缓存、临时下载、解压膨胀、磁盘高低水位。
- Milvus 查询/写入批次、Indexer 租约和重建周期。

## 配置不变量

`runtime_config.validate()` 至少保持当前检查：

- 心跳间隔小于租约时长。
- API 控制预留小于总容量，普通请求至少有一个槽位。
- HTTP transport 预算覆盖普通 API 加 SSE。
- 数据库控制预留后仍有普通连接。
- SSE 集群额度覆盖 API 进程，浏览器退避覆盖服务器 Retry-After。
- 每个导演 Worker 至少可分配 Harness；素材 Indexer 租约长于单次远端操作。
- 缓存低水位小于高水位；默认页大小不超过最大页大小。
- 外层工具超时覆盖文档预处理和 VLM 最长时间。

新增相互依赖参数时必须增加类似启动失败校验，不能只写文档提醒。

## 容量制定

- 队列上限以稳定完成速率 × 可接受等待时间计算，再用混合负载压测校准。
- API 并发以到达速率 × 目标处理时间加控制预留估算；不能只看单请求平均 50ms。
- MySQL 预算按最坏并发 SQL 数、事务持续时间和服务副本计算，不直接等于 `max_connections`。
- 外部服务变慢时收紧对应新任务准入，查询、取消、回收和交付保留额度。
- 所有容量数字都必须能在日志或状态接口观察；无观测的限额无法验证。

## 配置加载与秘密

`shared/configure.sh` 的顺序是 MySQL 基础 → runtime → sandbox-agent → 服务专属 → storage，后加载覆盖前者。正式 `.env/*.env`、凭证和 token 只放 `.data/` 或权限受控文件，不提交 Git。

- 同类型服务不使用不同服务专属额度覆盖。
- 启动时执行数据盘、配置范围和必需凭证检查，失败即退出。
- 修改运行配置后重启受影响服务；修改入口配置后重新 render、`nginx -t`、reload。
- 前端配置由 API 下发，页面刷新后生效；不得在 JS 再维护另一份默认容量真相。

完整当前参数见 [配置参考](../../deploy/CONFIGURATION.md) 和 [容量设计](../../deploy/CAPACITY.md)。
