# 直连媒体原件读取

2026-12-22，异步读取基线 `37d012a`。宿主按[旧项目退出步骤](../MEDIA_SELECTION.md#旧项目与旧账号退出)在现有任务、审批与租约下读取单件输入。禁止以本地文件存在、素材标题、旧供应商链接或外部编号授权。只允许服务端为原件读取请求签名，无上传、生成供应商请求、积分操作或生产路线开关。

## 设计和恢复矩阵

| 边界 | 成功事实 | 失败、并发和恢复 |
| --- | --- | --- |
| 授权快照 | 在已有用户、对话、任务、租约、修订和用途复核后，以当前会话行建立范围。附件由会话内未删除的 assets 行确定 | 拒绝其他用户、会话、已删除对象和失效状态。重连、失租和接管须重建授权，不能把序列化摘要当授权 |
| 方案引用 | 只用宿主从该会话已冻结工作区版本读取的 run_state。图、原片、音频角色及顺序、精确直连 Take 均与平台对象绑定 | 标识重复、错版、链接替代原件、缺失、清理、摘要变化一律停止。禁止切到最新 Take、相似文件或旧账号，不补发生成 |
| 读取 | 事务外按本次分配的字节和剩余时间预算，校验真实字节、SHA-256、类型与完整解码 | 断连、超时、进程退出或取消无外部写入。读取失败可在授权与总期限内核对原件。禁止绕过上限、扩大工作区或直接换存储重试 |
| 确认与提交 | 原审批范围含有序原件身份。实际执行前由宿主重新绑定、复核摘要、校验目标协议与能力 | 对象、角色、版本、顺序、任务或授权不一致须重新确认。若已提交只允许原单恢复，不能以输入读取失败推断未受理 |

## 宿主调用

[只读加载器](../../shared/direct_inputs.py)供直连审批编排和统一 Media Worker 共用。读取能力不会自动开放生成模式。实际编辑限[已授权 PNG 附件](direct-reference.md)，不承诺恢复旧项目的上传或作品。本批没有新增 SQL、Redis、队列、配置或 API 入口。已有 API 和导演工具不得接收宿主行、工作区根、路径、存储引用或绑定对象。宿主按原任务的用户、对话和审批锁定范围获取以下最小快照，释放数据库连接后才读取文件。

- `InputScope.from_parent(parent, owner_id=..., conversation_id=...)` 使用服务端已鉴权的活跃 conversations 行，至少含 id、owner_id、workspace。宿主先按 is_deleted=0、deletion_state=active 限定。工作区清单按既有字节和文件数限制读取。owner_id 来自登录态或已领取任务，不能取自传入的素材。
- `scope.asset(row, kind=...)` 只收当前会话内已完成的 assets 记录，至少含 id、conversation_id、media_type、object_ref。宿主按确切附件 ID 有界批量读取并限定会话和 is_deleted=0，禁止逐件回查、查名称或传入 asset_uploads 票据。直传对象复用平台验证过的 ETag 条件读取。复制会话后以新会话下已生效的附件行为准。预览图不替代原件。
- `scope.reference(state, run_id=..., item_id=..., kind=..., index=0)` 在宿主按同一会话、修订与运行取出的方案中选中原始引用。video_shots 支持 ref_images、source_clip_local 和 ref_audios，分别用 image、video、audio。原片只有序号 0。设计图传 `stage='design_image_stage'` 选 ref_images。序号从 0 起。引用失效或只剩旧上传地址时拒绝。
- `scope.take(state, run_id=..., item_id=..., kind=..., take_id=..., version=...)` 要求设计图或镜头下唯一且明确的历史版本。仅支持现有 `runs/<run_id>/generated/<item_id>_v<version>.png` 和同名 MP4 结构。没有精确版本的历史记录需先恢复原件。
- 工作区引用须命中当前会话清单中的原件 SHA-256 和大小。支持当前运行目录和共享的 uploads、_inputs、_research、_scratch/style_frames 子目录。宿主已有授权还原目录时，对绑定和读取均传入该绝对根目录 `root`。可移植路径用平台工作区占位符。未传根目录时从归档读取。禁止直接读取素材库缓存、未授权素材包或随意映射系统路径。素材包须先由既有授权链按精确版本取得并形成受控工作区原件。

以下为事务外读取历史图的示意。首次审批前 expected 为 None，复核时传入原审批中该件的 SHA-256。check 每次检查取消、租约和授权，失效时抛出异常。deadline 是整批剩余期限对应的单调时钟绝对值。

```python
scope = InputScope.from_parent(parent, owner_id=owner_id, conversation_id=conversation_id)
bound = scope.take(state, run_id=run_id, item_id=design_id, kind="image",
                   take_id=take_id, version=version)
loaded = await scope.async_load(bound, max_bytes=remaining_bytes, deadline=deadline,
                                expected_sha256=expected, check=check, store=runtime.store)
identity = loaded.identity()
```

`bound.identity()` 和 `loaded.identity()` 只含可序列化字段，使用 `direct-input/v1`。引用摘要覆盖对象版本、大小和归一化工作区相对键，排除临时目录、签名链接、旧任务编号和预览图。Take 版本为正整数，其余版本为引用摘要。ETag 附件首次读取前没有 SHA-256，故审批使用 `loaded.identity()`。按输入原顺序和用途把所有身份纳入原审批范围，连同计划、目标、修订、参数、路线和价格复核。仅比对文件 SHA-256 无法区分属主、版本或顺序。禁止保存加载对象本身、把字节写入日志或把身份直接发给模型。

## 资源与验证

- 单件取宿主剩余预算、MAX_UPLOAD_BYTES 和以下限制中的最小值。图片为 8 MiB 的单张 PNG 或 JPEG，视频为 50,000,000 字节的 MP4 单视频流且至多一条音轨，音频为 15,000,000 字节的单流 WAV 或 MP3。图像边长至多 8192，像素至多 16,777,216。加载通过后仍须按[路线能力](media-capabilities.md)和协议校验。当前直连图片编辑只向已核验的候选协议传入一张符合规格的 PNG。[视频参考](direct-video.md)进一步收紧输入规格和字节上限。原片和音频的读取支持不构成发单许可。
- 继续使用宿主任务准入、原审批数量上限、总读取字节预算、租约和取消检查。按序单件读取，每件扣减剩余预算。进程内并发上限为 PROVIDER_INFLIGHT_LIMIT 除以 MEDIA_WORKER_COUNT 向下取整，零实例时不读，满额立即退出。此限制不能替代集群准入。拒绝在 API 热路径按用户数启动解码进程。
- 读取期限至多 VIDEO_REVIEW_TIMEOUT_SECONDS，异步读取归档另取 TRANSFER_SECONDS 与剩余预算的较小值。无桶隔离夹具复用 plan_upload 只读子进程及 DSH_TOOL_TIMEOUT_SECONDS。宿主只用平台配置的 ObjectStore。私有暂存区在 DATA 数据盘，校验剩余空间。读取本地文件逐级拒绝符号链接、硬链接、非常规文件和大小变化。FFprobe 和 FFmpeg 通过 prlimit 限制单进程地址空间至 1 GiB，单次输出上限 16 KiB。强制本地解复用、关闭 MP4 外部引用、校验内容和完整解码。失败和取消释放本次暂存与并发占位。强杀残留按宿主私有暂存治理，禁止将旧暂存作为恢复依据。
- 归档错误的原码及原因保留在受控存储事件和内部异常链。公开提示只使用 Failure.public()。重启或回滚时停止新绑定，按[原单恢复规则](direct-worker.md)继续处理已提交任务。
- 在仓库根目录运行 `.venv/bin/python -B -m unittest discover -s tests -p test_direct_inputs.py`。迁移到异步的 [原件测试](../../tests/test_direct_inputs.py)通过，使用真实生成的 PNG、JPEG、MP4、WAV、MP3 和本地归档子进程。覆盖权限、历史版本、跨目录身份、篡改、越界路径、链接、类型不符、预算、取消、超时和公开错误。ETag 条件读取使用替身。未做线上对象存储、供应商请求、积分交易、强杀清理和十万并发实测。加载器不自行启用生产生成路线。

## Worker 异步读取设计与恢复矩阵

审批和执行共享同一份输入绑定。新入口 `await scope.async_load(bound, max_bytes=remaining_bytes, deadline=deadline, expected_sha256=expected, store=runtime.store, check=check)` 返回 LoadedInput。数据库和队列授权由宿主负责，加载器限于事务外的一件只读输入。API、导演、Indexer、网关、沙箱不接触私有存储配置。旧的同步加载入口已移除。

| 阶段 | 正常路径 | 出错、取消和恢复 |
| --- | --- | --- |
| 准入和授权 | 原会话范围、对象、角色、版本、用途、字节预算和原审批摘要均匹配 | 过期、删除、失租、错版或容量不足时停止，接管必须重建范围。禁止以反序列化凭据或替换后的引用读取 |
| 默认私有桶 | 持有一个 storage 名额，使用已校验的服务端 ObjectStore 和相同内容地址，以原生异步 GET 一次读取 | 不使用同步 SDK。超时、断流、重定向或错误凭证均停止，不换桶、不重试、不上传 |
| 附件桶 | 根据服务端 BOS 原引用单次异步 GET。直传附件须匹配原 ETag，内容地址须匹配原 SHA-256，读取后再核定真实摘要、大小、类型 | 同一 storage 预算。直传缺少 ETag、版本错误、不可读、损坏或审批后内容改变时停止，不转到默认桶 |
| 本机夹具或授权工作区 | 未配置桶的隔离夹具仅经有界 storage 池读取，授权目录以原相对键和版本取单个文件。文件读写、散列、私有暂存与清理放入 file 池 | 禁止将生产存储故障降级为本机读取。拒绝链接、目录逃逸或文件变化。断电残留按宿主维护规则清理 |
| 完整校验和返回 | 对同一私有文件描述符依次运行 FFprobe 和 FFmpeg，异步等待并限制 verify 名额。复核授权后才返回字节 | 超时、取消、解码错误或临时文件变更均不交付。取消中止连接及校验进程，等待本地读写收尾，关闭文件并释放名额。原生成若已提交则只走原请求对账 |
| 回滚与并发 | 输入只读，不更新版本、引用、积分和供应商状态。原请求前置复查继续由宿主在原围栏中进行 | 回滚须保留原件、原版本与所有已批准绑定，不通过旧上传或旧任务 ID 恢复 |

## 异步接线及验收

- 默认私有桶必须传入服务启动时预检通过的 `runtime.store`。与[异步归档](direct-archive.md)共享同一私有原点及签名方式。已授权资产以精确会话内记录生成 `scope.asset(row, kind='image')`，原 object_ref 至少含 size、sha256，绝不从调用参数拼装对象路径。归属和审批详见[引用加载](../../shared/direct_references.py)及[执行入口](../../edit-worker/direct_generation.py)。工作区的 reference 和 take 沿用同一身份规则。
- 服务端读取 [BOS 原件](../../shared/direct_bos.py) 不依赖默认桶。直传以 object_id、prefix、etag 和 size 确认版本，按摘要归档的对象使用 sha256、size 和原 prefix。首次获得摘要后保存完整审批身份，执行时传入 expected_sha256，并在发单事务内重新核对输入授权。禁止将 ETag 当作 SHA-256。
- 调用方必须在原任务准入下按件加载，传入剩余字节和单调时钟绝对期限。check 支持同步或异步检查，抛异常即失败。同步检查由本地池执行，不应持久阻塞或占用 SQL 连接等待媒体任务。宿主须在失租、取消时同步取消进行中的异步读取。文件、存储及校验分别复用 [direct_local](../../shared/direct_local.py) 的有界资源。原件最多一份文件大小的私有暂存及控制开销。校验两次串行使用[同一进程管理](../../shared/direct_outputs.py)，输入标准输出和错误输出合计最多 16 KiB，产物校验仍为 64 KiB。取消、超时和异常均终止本次校验进程并回收资源。
- 在工作树运行 `PYTHONPATH=.:tests:edit-worker .venv/bin/python -B -m unittest test_direct_inputs test_direct_storage test_direct_bos test_direct_outputs test_direct_pool_limits`。19 项输入测试全部走异步加载器或其授权层，覆盖隔离无桶、本地原件、真实回环签名 S3 GET、BOS 读取替身、无同步回退、字节和摘要篡改、声明类型、存储等待与超时、进程取消及输出限额。BOS 协议和 S3 协议另有本地模拟服务测试。此组测试使用隔离环境。另见[真实读写验证](direct-reference.md)，尚待跨实例和十万用户压测。
- 按[发布清单](../../docs/checklists/deployment.md)保留原审批、对象、配置和未完成外部请求，检查同类 Worker 运行参数及原私有桶签名预检。部署后验证授权原件读取、接管、取消、存储故障和活动槽位释放。回滚保留已建立的引用与原请求身份，禁止因缺失原件再次发单。
