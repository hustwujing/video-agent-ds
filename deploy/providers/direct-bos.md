# 直连参考原件的 BOS 只读传输

## 设计与恢复矩阵

这是受信媒体宿主读取已授权原件的私有接口。对话归属、任务、租约、原版本和选择范围仍由调用方按 [InputScope](../../shared/direct_inputs.py) 与已批准快照验证。读取不创建发送许可、不冻结或核销积分、不变更供应商请求。审批和实际发送之间需再次核实原始身份及完整 SHA-256。

| 边界 | 已知事实及恢复 |
| --- | --- |
| 引用缺失、未完成票据、跨会话或版本不符 | 授权层拒绝，不使用文件名猜测原件，不取预览。直传附件必须同时具备原前缀、对象 ID、大小和 ETag。内容寻址附件须有完整摘要 |
| 原点、签名、DNS 或目标不安全 | 不连接。仅用原配置和原引用排查，禁止降级到浏览器下载地址、其他桶、代理或跳转 |
| 发送后超时、断网、拒绝、重定向或版本不符 | 本次只读失败，移除本次暂存。一次调用只发一个 GET，禁止自动跟随、重试、提交生成或把错误当作原件不存在 |
| 收到 200 但字节、编码、ETag 或摘要不符 | 停止使用原件，不更新引用。原始错误仅保留受控阶段和状态。上层指引用户核查原附件，未提交项按原订单处理 |
| 取消、失租、进程退出、重复或并发恢复 | 取消中断连接，等待本地写入收尾并清理本次文件。强退出后的孤立私有目录由宿主维护。后续仅允许重新授权后按原引用读取，不以 GET 成功恢复或重发已受理的生成 |
| 已生成、已结算或已解冻 | 不通过重读原件改变原决定。只按原账本核对受理、交付和交易。恢复已受理项不得依赖重新取图才能查询供应商 |

## 接入与容量

宿主在事务外调用 [fetch_bos](../../shared/direct_bos.py)。上层 `async_load` 持有一次 `limit_io("storage", end)`，传入已授权的 BOS 引用、独占私有目录下尚不存在的绝对文件路径，以及单调时钟截止值。成功后文件权限为 0600，由上层复核摘要、大小、媒体类型和可解码性并清理。失败按原有输入错误处理，超时保留 `TimeoutError`，412、确定的版本或摘要冲突映射为 direct_input_changed，其他读取失败返回受控 `OSError`，取消继续传播。内部事件 `media.bos_fetch_failed` 保留阶段、HTTP 状态、耗时和受限异常链。清理失败记录 `media.bos_cleanup_failed`。禁止记录地址、密钥、签名、对象标识、内容及响应正文。

- 复用宿主配置 `XIAOBAI_BOS_ENDPOINT`、`XIAOBAI_BOS_BUCKET`、`XIAOBAI_BOS_REGION` 和原 BOS 凭证。按 [ObjectStore.key](../../shared/objects.py) 使用原引用的前缀和键，禁止用当前默认前缀覆盖。仅允许 path-style SigV4 GET。直传引用将原强 ETag 规范为双引号形式，签入 `If-Match` 并要求响应中恰有一个 ETag，接受成对双引号或裸值，按不含引号的令牌逐字节匹配。拒绝弱标签和重复值，即便返回 200 仍必须核对。有 SHA-256 时同时比对实际摘要。要求状态 200、匹配的 Content-Length、原始编码和完整字节数。
- 一个原件至多一次 DNS 解析和一次连接。复用直连 DNS 配额，拒绝空结果和超过 128 条的结果。原件与运行对象均只允许宿主固定的 `http://shjd-boss.bilibili.co`，禁止直接配置 IP。解析结果必须全部为 RFC1918 IPv4。混合地址、回环、链路本地和共享地址均拒绝。核验全部候选后只连接首个数字地址，保留原 Host。禁用代理、重定向、备用端点和 SDK 重试。
- 沿用集群按实例均分的存储、DNS 和本地文件预算。连接同时受 `BOS_CONNECT_TIMEOUT` 和原截止约束，收发使用同一个单调时钟截止值。原生异步收发，签名和文件工作使用有界本地池，按约 128 KiB 分块写入。原件大小不超过 50,000,000 字节、`MAX_UPLOAD_BYTES` 和上层按媒体类型核定的限制。无新配置、SQL、Redis 状态或后台队列。

## 验证和启用条件

在仓库虚拟环境运行下列离线回归。

```bash
PYTHONPATH=.:tests:edit-worker python -B -m unittest test_direct_bos test_direct_storage test_direct_async_http test_direct_archive test_direct_inputs
```

此前 57 项通过，含合成凭证签名比对、域名及地址边界、超时取消、条件读取、内容错配、私有文件和授权复验。另在目标机预检 HTTP 域名全部地址均为私网。隔离附件的 HEAD 与 GET 均返回裸 ETag，错误 If-Match 仍收到 200。实际比对成功拦截错版，测试对象已清理。未做十万并发验证。启用前须在目标宿主预检全部解析结果和端点信任边界。HTTP 依赖可信私网，解析异常或出现非 RFC1918 地址时停止启用并核查配置。用获授权的隔离原件验证正常与过期 ETag、原字节摘要和清理情况，核对实际调用路径及脱敏日志。回滚时暂停该输入路径的新准入并排空在途读取，保留已批准的对象版本和已有订单的恢复能力。


固定域名后，以下 33 个离线回归使用纯内存传输模拟和 SDK Stubber。覆盖 BOSS 原件、运行对象、分片签名、迟到完成核验与方案快照，不启动对象存储服务。额外 5 个 API 用例通过本机独占的临时 MySQL 8.0.46，覆盖并发登记、取消、过期、权限、回滚与重放。执行前核对本机 Docker 及镜像条件，见[隔离压测说明](../ISOLATED_ARRIVAL.md)。这些测试不代表现网 BOSS 可用性或容量。

```bash
env -i PATH="$PATH" PYTHONPATH=.:tests .venv/bin/python -B -m unittest test_transfer_upload test_direct_storage test_direct_bos test_direct_workspace
env -i PATH="$PATH" PYTHONPATH=.:tests:edit-worker TRANSFER_API_MYSQL=1 .venv/bin/python -B -m unittest test_transfer_api
```
