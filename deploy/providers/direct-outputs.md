# 直连生成产物的受控收集

适用[五条候选路线](direct-adapters.md)的单件候选产物。仅媒体 Worker 可在核验原账本、所有者、版本、授权、租约、下载预算与存储预算之后调用。API、导演、Indexer 和网关不执行下载或解码。按[供应商规范](../../docs/standards/13-media-providers.md)和[交付结算规范](../../docs/standards/14-credit-settlement.md)执行。未启用生产入口。

## 恢复设计

| 事实 | 唯一允许的后续动作 |
| --- | --- |
| 回执未成功、身份缺失或冲突 | 拒绝收集，保留原受理状态并核对同一笔请求 |
| 下载超时、中断、来源已失效 | 保留上游完成事实。只在原项预算内重新收集，必要时按原任务查回定位符。同步接口无原件时转核查 |
| 字节、格式、音轨、时长、尺寸、摘要异常 | 阻止发布，保留诊断和原结果。禁止覆盖历史版本或重新生成 |
| 本地写入中断、进程退出 | 未命名的临时文件随描述符关闭回收。已发布的本地文件按账本摘要离线复验 |
| 并发收集、重复回执、重启接管 | 原身份对应唯一目标，只允许首次创建。并发冲突复验已有摘要，一致则复用，不一致则核查 |
| 取消竞态、迟到回执、失租、下架 | 仍按原路线保存原结果，不能推进新版本。禁止把取消申请当成确认取消 |
| 对象归档失败、事务回滚、结算故障 | 按原请求和内容摘要恢复同一产物。宿主核验持久引用后在原业务事务幂等交付与核销。到期未交付按平台兜底规则处理 |

本地收集不操作 SQL、Redis、任务状态、积分、供应商创建、取消或结算。临时 URL、进程内字节和本机文件均不得作为唯一恢复依据。宿主须保留受保护的原请求、回执、产物定位及摘要。未完成归档和交付前禁止宣告成功或核销。

## 收集与复验接口

[实现](../../shared/direct_outputs.py)以 `await collect_output(adapter, intent, result, directory, *, allowed_hosts, deadline, expected_sha256=None)` 处理单份成功回执。传入可信的 `DirectMediaAdapter`、原始 `MediaIntent` 和 `Result`。同步图像的原始身份依赖宿主按请求隔离回执。异步视频还核对原路线和请求号，宿主须与账本核实原任务号。目录必须是当前用户所有的私有目录并提供规范绝对路径。测试和执行均在数据盘进行。

- `allowed_hosts` 是原路线版本核准的小写域名 frozenset，上限 32 项。只允许 HTTPS 443 精确匹配和一次 GET，不附加供应商凭证，不跟随跳转，保留签名查询参数。使用[直连解析器](../../shared/direct_media_http.py)检查全部解析地址并固定连接目标，沿用原主机名进行 TLS 校验。HTTP 必须为 200，MIME 与路线一致，不接受压缩、不一致长度和冲突传输编码。
- `deadline` 是单调时钟截止时刻，总期限受现有 TRANSFER_SECONDS 限制。单次每进程最多持有一个本地名额，份额沿用 PROVIDER_INFLIGHT_LIMIT 除以 MEDIA_WORKER_COUNT 向下取整。单次仅一个连接或一个解码子进程，128 KiB 分块。有界目录检查和磁盘预留后才能开始。图片最多 18,000,000 字节，视频最多 50,000,000 字节，均为本地保护。
- Linux 需支持 O_TMPFILE、/proc/self/fd 和 linkat。未命名文件通过校验后首次链接到按原任务范围生成的名字，不覆盖已有文件。离线复验调用 `verify_output(adapter, intent, path, *, deadline, expected_sha256)`，摘要必须来自受信账本。文件须为当前用户所有、私有、单硬链的真实普通文件。禁止凭路径或摘要单独推断归属。
- 使用 prlimit 将 ffprobe 地址空间限制在 1 GiB，单次分配 64 MiB，单解码线程，输出 64 KiB，限定本地协议及解封装器，按帧完整解码。仅允许单路视频流，图片只允许单帧 PNG 或 JPEG，像素须与意图相同。视频只接受静音 H.264 MP4，检查容器分块完整性、帧率、时间戳、每帧尺寸和容器时长。Ark 为 864×496，HappyWan 与 PixVerse 为 854×480，24 fps。帧数只接受请求秒数乘 24 或实测多一帧，记录流时长微秒值，容器毫秒舍入只容许 1 毫秒差。该限制是候选验证策略，不授权启用路线或增加计费时长。
- `CollectedOutput` 包含 path、sha256、size_bytes、content_type、width、height、frames、duration_us 和 has_audio。路径只供宿主使用。失败抛出 `CollectionError`，内部保留 issue、HTTP 状态及受控异常位置，用户只读取 `failure.public()`。身份冲突标为 unknown，已确认上游完成的处理故障标为 completed，均禁止自动重提。

## 验证与缺口

根目录使用项目虚拟环境执行 `python3 -m unittest discover -s tests -p 'test_direct_outputs.py'`。仅有私有探测目录时执行 `PYTHONPATH=. python3 -B tests/test_direct_outputs.py --evidence-root "$PRIVATE_PROBE_DIR"`。[测试](../../tests/test_direct_outputs.py)使用本机 FFmpeg 构造故障和合法媒体，网络只用替身。11 份已留存的探测实物离线复验通过，未创建新任务。产物校验不证明真实网络下载、最终归档、持久交付、积分账务或十万用户并发。上生产前须验证实际域名、MIME、配置、集群准入、磁盘与内存预算、工具路径、进程退出和跨实例恢复。仅同步本模块不要求重启在途服务。
