# V6 镜头的直连视频参考

## 编码前恢复矩阵

本项在现有导演 plan_patch 工具内修改已保存的镜头输入。沿用[素材边界](direct-materials.md)、[编译与批准](direct-story.md)、[独立执行](direct-dispatch.md)以及[任务恢复清单](../../docs/checklists/task-extension.md)。不增加队列、角色、外部请求权限或参考输入的默认选项。用户可明确指定一件视觉参考，再选择是否另附声音参考。只有[已探测的双视觉组合](dual-reference.md)可同时指定 PNG 与 MP4，不能再附声音参考。不保证复制画面、音轨或音色。

| 场景 | 证据与处理 |
| --- | --- |
| 工具入参、范围或素材不合规 | 只接受明确镜头集合和当前会话平台附件 ID。缺号、重复、串会话、删除、类型错误、混入路径或旧上传标识直接拒绝。原方案、账户和队列不变 |
| 现有原片、角色干声、剪辑音轨、背景音乐或历史 Take | 不推断直连用途。与生成输入冲突时拒绝，不删除或改写原绑定。后期音轨不进入原请求。显式解绑只移除直连选择 |
| 目标已完成、受理中、失租、取消、并发修改 | 保留原工作区和原任务。在导演原租约、会话锁、无活动媒体及工作区 CAS 下发布，附件在提交前重新批读。旧版本、对象漂移或目标不再待生成时拒绝 |
| 超时、断网、进程退出、回执未知 | 使用同一 turn 和原工具参数摘要读回已提交回执。临时状态和未发布的内容寻址对象不能授权新生成。原子提交工作区、投影、确认范围、工具回执和事件。通知在提交后发出 |
| 修改输入或解绑 | 目标输入进入 generation_scope 的逐镜摘要，原确认失效，重新核对规格、费用和审批。旧授权不因修改而扩大。未完成审批不发送、不冻结 |
| 已冻结、已受理、结果未知、迟到或供应商拒绝 | 按原批准快照和原任务恢复，不重发、不从当前方案重建。实际交付才核销，未交付按[原积分规则](credit-expiry.md)处理。用户解冻、供应商占位和平台成本相互独立 |
| 代码撤回 | 停止新发，保留已提交明细、快照、素材和原单恢复。禁止使用会忽略直连参考的旧编译器对现有方案报价或提交 |

## 显式协议

调用 plan_patch，stage 为 bind_uploads。每次选择一组镜头，共用同一份参考。下列编号均为占位示意。

~~~json
{"shot_ids":["shot_01"],"video_reference_asset_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}
{"shot_ids":["shot_03"],"image_reference_asset_id":"cccccccccccccccccccccccccccccccc","audio_reference_asset_id":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}
{"shot_ids":["shot_02"],"video_reference_asset_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","audio_reference_asset_id":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}
{"shot_ids":["shot_01"],"image_reference_asset_id":"cccccccccccccccccccccccccccccccc","video_reference_asset_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}
{"shot_ids":["shot_01"],"clear_video_references":true}
~~~

图片和原片同时选择时固定先图后原片。仅当另附独立 WAV 时须为有声镜头，其他组合须为静音镜头。五秒双视觉组合的原片自带 AAC，按原件完整发送，输出无声。逐镜核对 shot_spec.audio_enabled 与已有 enable_audio，不依据全片默认值补造。图片只收 image/png，原片只收 video/mp4，声音只收 audio/wav 或平台等价的 audio/x-wav。类型声明不证明原件可用。报价和意图前须由宿主按同一会话、账户、原件版本及实测组合验证，缺少证据拒绝。不得用 asset_ids、audio_role、上传缓存、台词、原片依赖或文件名称推断直接参考。

镜头行 direct_video_refs 保存本镜头 shot_id 和明确用途对应的附件 ID。只授予原方案的素材选择，不授予内容访问、外发或扣款权限。缺少绑定返回空选择，存在畸形字段、串镜或与现有生成输入冲突则拒绝。按[模型探测](../../docs/checklists/model-probing.md)及[逐路线接入](../../docs/checklists/provider-integration.md)单独决定是否开放售卖。

## 事务与边界

- 本协议与普通 bind_uploads 的 asset_ids 分支互斥。只能单独调用，禁止嵌入 batch、角色槽位、剧本、任意镜头字段。新选择替换目标上的整组直连参考，不合并旧声音。普通修改不得悄悄引入、移除或篡改留存镜头的参考，也不得改变其声音开关形成矛盾。
- 复用原导演工具的会话锁及原工作区发布事务。绑定前、发布前各增加一次 assets.uk_asset_id 主键式批读，限定 conversation_id、未删除、原件引用不超过 16 KiB。按附件 ID 排序取得共享锁，每次至多 2 行。发布前比对两次的 ID、名称、媒体类型和对象引用。解绑不查附件，丢失的附件不会阻断解绑。无逐镜 SQL 或新增表、队列、Redis 键、常驻进程。
- 单次至多 GENERATION_SCOPE_TARGET_LIMIT 个明确镜头。仅在事务外读取一次当前作品的内容寻址方案，校验字节数和摘要，私有临时目录内生成一次新方案并写入不可变对象。两次传输串行，共用 DSH_TOOL_TIMEOUT_SECONDS 总时限，受现有导演份额及方案大小、结构和磁盘门槛约束。此阶段不下载附件、不写上传索引、不请求供应商。
- 复用 tool_receipts 的原 turn 和参数摘要。同一轮已提交的完全相同调用返回原回执，不重新应用修改。断线恢复以当前工作区和原回执共同核对。部署需同步导演、方案编译、审批快照和媒体执行端，确认新旧进程不会混用输入协议。

## 隔离验收

在仓库根目录、已有测试依赖与本机一次性建库权限的环境运行。MySQL 凭证由测试环境注入，不记录到命令或日志中。

~~~sh
DIRECT_VIDEO_REFS_MYSQL=1 XIAOBAI_DB_HOST=127.0.0.1 PYTHONPATH=.:tests:edit-worker .venv/bin/python -B tests/test_direct_video_refs.py -v
PYTHONPATH=.:tests:dsh-worker:edit-worker .venv/bin/python -B -m unittest test_direct_story test_director_routing_contract test_storyboard_injection_contract test_plan_uploads
~~~

首命令强制启用隔离库用例，检查真实上传、V6 初始化、MCP plan_patch 调用、保存对象、逐镜授权摘要和回执。对工具开始与结束的 call_id、操作名、结果及预期失败码和副作用状态作断言。覆盖两种静音和两种带声音参考的组合、明确解绑、同参重放、串会话、错误字段、普通素材冲突、原件删除、并发方案变更。核对同一镜头在 direct_story 的素材选择、提示词、意图及路线参数检查。确认没有生成作业、积分订单、冻结或供应商下载。普通素材冲突用例使用真实本地 V6 方案编译器，其余直连绑定用例禁止启动该编译器。

以上仅为隔离验证。未覆盖真实供应商生成、授信、生产部署、跨实例断电恢复及十万人同时到达，不能据此放开路线。
