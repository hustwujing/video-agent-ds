# 工作区内容寻址对象发布

## 适用范围

默认运行对象的 `ObjectStore.put/get` 来自 API 工作区恢复、导演会话读写、统一媒体 Worker 的检索、编辑、快照及内部卡片文件。发布使用[统一对象配置](SERVICE_CONFIGURATION.md#对象存储和上传)，原始引用仍为 `size/sha256`。不改数据库、消息、前端、托管 BOSS 配置、素材包、模型和价格。现有素材库前缀、用户直传的版本化原件、Range、独立分镜子进程和导出分片协议另有身份和恢复要求，本次不改变。

[工作区入口](../shared/objects.py)的同步调用者继续在原获准的任务线程内等待，不能在运行中的事件循环内嵌套调用。网络复用[异步单次交换](../shared/direct_storage.py)，签名只允许配置的 BOSS 内网地址，验证全部 DNS 答案，禁用代理、跳转、连接复用、Expect 和自动重发。每个请求独立关闭连接，空对象也显式发送长度与摘要。上传按实际字节复算 SHA-256，最后一块发送前拒绝变化的源文件。回执要求 HTTP 200、零响应长度和单个合法 ETag，兼容裸值及成对双引号。ETag 仅为对象版本信号，不可推断内容摘要。GET 完整验明大小和 SHA-256 后原子替换目标，失败保留原文件。

## 上限和恢复

- 同类服务沿用相同配置。现有各入口、租约和集群任务名额保持不变。每进程工作区网络、DNS 和本地文件池分别受 `OBJECT_TRANSFER_CONCURRENCY` 约束。每份传输一次仅有一个已提交本地操作，块大小 128 KiB。DNS 超时未返回时仍占用原解析名额。工作区不借用供应商配额，媒体 Worker 数为零时导演和 API 仍可读写工作区。
- 等待名额、传输及核对共用一次 `TRANSFER_SECONDS` 期限。连接受 `BOS_CONNECT_TIMEOUT`、每次网络等待受 `TRANSFER_SOCKET_SECONDS`、PUT 回执另受 `BOS_READ_TIMEOUT` 限制。单对象沿用上传协议硬上限 5 GiB。核对最多额外读取一次原对象，不增加数据库往返。关闭和取消等待当前本地文件操作结束。慢磁盘可能使回收晚于网络期限。
- 已开始发送但缺有效回执时记录 `media.storage_failed` 和 `object.put.unknown`，仅对同桶、同键做一次 GET。完整大小和 SHA-256 一致才记录 `object.put.reconciled`。不存在、错版、损坏、无剩余时间或无法读取均不得补写，记录 `object.put.reconciliation_failed` 和 `object.access_failed`。保留原始异常链与阶段，禁止输出 URL、签名、凭据、响应正文或文件内容。
- 核对只证明原对象可用。发布仍由原租约和当前工作区版本裁决。失租、用户取消或进程退出不得据此完成、覆盖或删除任务。退出时没有持久发布证明的对象按原引用和日志人工核对，不推断未收到请求、不重提原业务或付费订单。回滚前先核查未知写入，保留证据和未确认对象。

## 发布与验证

按[部署清单](../docs/checklists/deployment.md)核验远端提交、在途任务和清理项，备份当前代码与配置，检查 Nginx。发布已核准版本至同类服务，确认 API、导演、统一媒体 Worker 和引用相同模块的辅助进程实际 PID、配置和日志。回滚使用原备份代码与配置，核对原任务终态及对象；不得借回滚重发。Indexer 与网关沿用原协议，无需索引迁移。

离线使用 `PYTHONPATH=.:tests:experiments/video-agent .venv/bin/python -m unittest -q test_workspace_object_transport test_direct_storage test_direct_bos test_infrastructure_errors test_direct_local`。正式复审完成后，用已加载授权 BOSS 配置的 Git 工作树运行下列专项，须先将生成器的新 ID 纳入统一清单。

```bash
umask 077
report_dir=$(mktemp -d .data/boss-workspace-XXXXXXXX)
XIAOBAI_RUN_REAL_WORKSPACE_OBJECTS=1 .venv/bin/python scripts/run_real_machine_cases.py \
  --affected boss_workspace --suite-timeout-seconds 900 --output "$report_dir/report.json"
```

`RM-BOSS-WORKSPACE-001` 属于真实依赖加故障注入。脚本在 `.data/workspace-probes/<执行编号>/` 私有落盘意图，仅接触专属 `probes/<执行编号>/` 下预分配的两个键。HEAD 核空后依次上传空对象和 43876 字节的自造文件，仅在第二个真实成功响应通过协议验证后注入一次超时。核对原 GET、完整恢复、两次 PUT 和三次 GET 的顺序、字节及错误日志。验证成功后逐键删除、HEAD 确认不存在并登记清理。任一步异常须查私有意图和原资源，禁止盲目重跑或按前缀批删。该项不覆盖 Agent、SQL、真实业务入口或容量，仍需另验原 `RM-V6-LIVE-REFERENCE-001` 及受影响历史套件。

同一真机用例在专属对象清理前还会通过实际宿主子进程执行规划附件整件回读及编剧分页。分页从第 1023 字节读到第 8192 字节（两端均含），要求 206、范围和对象总长完全对应。以本次随机原件核对 7,170 字节摘要，保留两个独立工具记录。无额外上传，仍只允许删除本轮清单内且已验证的键。
