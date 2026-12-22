# 直连媒体原件读取

2026-12-22，基线 `f62050a`。宿主按[旧项目退出步骤](../MEDIA_SELECTION.md#旧项目与旧账号退出)在现有任务、审批与租约下读取单件输入。禁止以本地文件存在、素材标题、旧供应商链接或外部编号授权。此模块无上传、签名、供应商请求、积分操作或生产路线开关。

## 设计和恢复矩阵

| 边界 | 成功事实 | 失败、并发和恢复 |
| --- | --- | --- |
| 授权快照 | 在已有用户、对话、任务、租约、修订和用途复核后，以当前会话行建立范围。附件由会话内未删除的 assets 行确定 | 拒绝其他用户、会话、已删除对象和失效状态。重连、失租和接管须重建授权，不能把序列化摘要当授权 |
| 方案引用 | 只用宿主从该会话已冻结工作区版本读取的 run_state。图、原片、音频角色及顺序、精确历史 Take 均与平台对象绑定 | 标识重复、错版、链接替代原件、缺失、清理、摘要变化一律停止。禁止切到最新 Take、相似文件或旧账号，不补发生成 |
| 读取 | 事务外按本次分配的字节和剩余时间预算，校验真实字节、SHA-256、类型与完整解码 | 断连、超时、进程退出或取消无外部写入。读取失败可在授权与总期限内核对原件。禁止绕过上限、扩大工作区或直接换存储重试 |
| 确认与提交 | 原审批范围含有序原件身份。实际执行前由宿主重新绑定、复核摘要、校验目标协议与能力 | 对象、角色、版本、顺序、任务或授权不一致须重新确认。若已提交只允许原单恢复，不能以输入读取失败推断未受理 |

## 宿主调用

[只读加载器](../../shared/direct_inputs.py)供直连审批编排和统一 Media Worker 共用。本批没有新增 SQL、Redis、队列、配置或 API 入口。已有 API 和导演工具不得接收宿主行、工作区根、路径、存储引用或绑定对象。宿主按原任务的用户、对话和审批锁定范围获取以下最小快照，释放数据库连接后才读取文件。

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
loaded = scope.load(bound, max_bytes=remaining_bytes, deadline=deadline,
                    expected_sha256=expected, check=check, store=store)
identity = loaded.identity()
```

`bound.identity()` 和 `loaded.identity()` 只含可序列化字段，使用 `direct-input/v1`。引用摘要覆盖对象版本、大小和归一化工作区相对键，排除临时目录、签名链接、旧任务编号和预览图。Take 版本为正整数，其余版本为引用摘要。ETag 附件首次读取前没有 SHA-256，故审批使用 `loaded.identity()`。按输入原顺序和用途把所有身份纳入原审批范围，连同计划、目标、修订、参数、路线和价格复核。仅比对文件 SHA-256 无法区分属主、版本或顺序。禁止保存加载对象本身、把字节写入日志或把身份直接发给模型。

## 资源与验证

- 单件取宿主剩余预算、MAX_UPLOAD_BYTES 和以下限制中的最小值。图片为 8 MiB 的单张 PNG 或 JPEG，视频为 50,000,000 字节的 MP4 单视频流且至多一条音轨，音频为 15,000,000 字节的单流 WAV 或 MP3。图像边长至多 8192，像素至多 16,777,216。加载通过后仍须按[路线能力](media-capabilities.md)和协议校验。当前直连图片编辑只向已核验的候选协议传入一张符合规格的 PNG。原片和音频的读取支持不构成发单许可。
- 继续使用宿主任务准入、原审批数量上限、总读取字节预算、租约和取消检查。按序单件读取，每件扣减剩余预算。进程内并发上限为 PROVIDER_INFLIGHT_LIMIT 除以 MEDIA_WORKER_COUNT 向下取整，零实例时不读，满额立即退出。此限制不能替代集群准入。拒绝在 API 热路径按用户数启动解码进程。
- 读取期限至多 VIDEO_REVIEW_TIMEOUT_SECONDS，归档复用 plan_upload 只读子进程及 DSH_TOOL_TIMEOUT_SECONDS。宿主只用平台配置的 ObjectStore。私有暂存区在 DATA 数据盘，校验剩余空间。读取本地文件逐级拒绝符号链接、硬链接、非常规文件和大小变化。FFprobe 和 FFmpeg 通过 prlimit 限制单进程地址空间至 1 GiB，单次输出上限 16 KiB。强制本地解复用、关闭 MP4 外部引用、校验内容和完整解码。失败和取消释放本次暂存与并发占位。强杀残留按宿主私有暂存治理，禁止将旧暂存作为恢复依据。
- 归档错误的原码及原因保留在受控存储事件和内部异常链。公开提示只使用 Failure.public()。重启或回滚时停止新绑定，按[原单恢复规则](direct-worker.md)继续处理已提交任务。
- 在仓库根目录运行 `.venv/bin/python -B -m unittest discover -s tests -p test_direct_inputs.py`。本批 [13 项离线测试](../../tests/test_direct_inputs.py)通过，使用真实生成的 PNG、JPEG、MP4、WAV、MP3 和本地归档子进程。覆盖权限、历史版本、跨目录身份、篡改、越界路径、链接、类型不符、预算、取消、超时和公开错误。ETag 条件读取使用替身。未做线上对象存储、供应商请求、积分交易、强杀清理和十万并发实测。本批不启用新入口。
