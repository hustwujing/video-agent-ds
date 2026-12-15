# V6 完整分镜修订与历史保留

自由创作 `free_create` 的完整修订可以增删镜头和改变顺序；模板/融合采用精确既有镜头 `patch_existing`，保留未涉及镜头和原 source/segment/槽位关系。新增镜头或创建/移除原片映射缺少精确契约时明确拒绝，原计划不变。主导演可以另建明确的新方案，不能暗中更换 blueprint、素材版本或原付费身份。本记录不代表已经部署或执行付费生成。

## 私有协议与权威

DSH 先读取当前会话的已完成 storyboard task 和准确 revision，并从服务端对象取完整 artifact。仅该路径调用 `plan-storyboard-replace --run-id ... --payload-json ...`，模型公开 `plan_patch` 没有此 stage，也没有可开启替换的布尔参数。

payload 严格五字段：`task_id`、`revision`、`expected_plan_version`、`expected_state_hash`、`artifact`。版本取原 `state.plan_version`，与 script_confirmation 的准备版本一致；摘要为 `shared.db.fingerprint(state)`。artifact 必须同时含完整 `script_shots`、`staging_bible`、`script_doc`。Core 本地文件锁下再校验版本和完整摘要。相同原版本、摘要、task/revision、artifact 摘要重入返回原已发布结果，不重复归档或生成。

最终发布仍由 DSH 同事务核验 turn、lease、workspace CAS、无活动媒体任务及完成 task/revision；同步 workspace/文件投影、creative/generation 投影、工具回执及事件。整批修订显式失效该 run 全部 pending/approved SQL 确认并释放对应引用，防止输入不变的全局图片 scope 仍匹配；consumed 授权和原 media/provider 账本保持历史身份。Core 的 JSON stale 标记不替代 SQL 权威。

## 编译与素材

自由创作的新活动镜头集合、排列、script_output、outline 和 post video_sequence 都严格等于新 artifact。结构化 staging、blocking、beats、continue_from_shot 进入实际 Shot Sheet 编译，缺依赖、重复 ID、自环及循环在写文件前拒绝。镜长须为有限的 2–45 秒数值。

原 run 的 blueprint、bound_characters、素材版本绑定、预算与已花费积分、取消标记保持。槽位和角色引用只从原已固定的 shot_spec/ref_images 构建有界注册表；角色临时不出场后重新出现仍使用原引用。不读取最新角色目录、不选新版本。新镜头存在多份不一致角色参考或无法准确绑定时拒绝；不会猜原片与新增镜头的对应关系。同编号镜头明确绑定的上传图片保留原对象引用。

自由创作修订的活动视频镜头全部为新输入、pending，当前 takes 为空、active_take_index 为空，旧结果不冒充新产物。旧镜头专用设计结果不成为新输入，原完整元信息进入历史。全局已固定设计素材仍保留；原语义 QC、后期输出、移除的声效及旧完整计划均可在历史快照查询。修订本身不提交供应商请求。

## 不可变历史和版本下界

每次保存完整旧 run_state 的不可变历史文件 `runs/<run>/history/storyboard/<旧版本>-<SHA>.snapshot`，内容为原始 JSON 字节，含所有旧镜头、Take、task_id、media_job_id、原路径、选中项、确认快照、QC 和后期元信息。扩展名使 ObjectStore 的 portable JSON 路径转换不改写历史字节；只读历史禁止作为运行恢复输入。当前 `storyboard_history` 只保留 count、累计 bytes、latest 文件路径/大小/SHA256/旧 plan_version/schema/格式/移除 ID；旧快照中的 latest 构成可查历史链，不把旧完整状态无限嵌入当前 JSON。build_ui_view 投影该摘要，历史文件通过既有 workspace 游标分页／文件读取查询。

宿主按 `原 manifest | 本次 snapshot` 发布新 workspace，修订不删除任何原文件键；所有历史 Take 原件、旧设计图、上传对象和原历史快照仍是 manifest 的直接引用。存储盘点以该完整权威 manifest 识别对象，不依赖递归解析 .snapshot 才保留原媒体。不能在后续发布中将 workspace 替换成仅当前镜头所引用的文件集合；原 run 的素材版本绑定继续保留。

所有曾出现的视频镜头的最高真实 Take 版本存入 `take_version_floors`，活动镜头带准确 `take_version_floor`。执行器以该下界和当前 takes 最大版本加一写新文件；删除后恢复相同 shot_id 也不覆盖原 `_vN`。下界不是 Take、外部请求或授权，不能用于回执复用。未知／无效历史版本直接阻断，不能猜测。

历史文件先写唯一临时文件并 fsync，再以排他链接发布，冲突只允许完全相同原字节；当前计划用既有原子 rename 更新。归档发布失败清理本次临时文件；当前状态写入失败时旧计划保持，完整未引用历史候选可供同摘要重入。宿主 SQL 发布失败不发布候选 workspace，原权威计划与所有历史对象保持。无需删除原历史才能恢复。

## 资源与恢复矩阵

| 边界／故障 | 行为 |
| --- | --- |
| 镜头数 | 使用 GENERATION_SCOPE_TARGET_LIMIT，当前 HOST 100 |
| 每次 envelope、原／新 state | STORYBOARD_REVISION_STATE_BYTES，默认 8 MiB；读原文件最多上限加一字节 |
| 每 run 历史修订次数 | STORYBOARD_REVISION_HISTORY_LIMIT，默认 100；到限拒绝，不删旧档 |
| 累计历史字节 | STORYBOARD_REVISION_HISTORY_BYTES，默认 128 MiB；到限拒绝 |
| 历史镜头版本下界 ID | 最多 GENERATION_SCOPE_TARGET_LIMIT × HISTORY_LIMIT |
| 槽位／角色参考 | 槽位最多24，引用受 MAX_INPUT_FILES 限制，且整状态受字节限制 |
| 旧版本、迟到或并发修订 | 文件锁＋原完整 hash/version、宿主 SQL CAS，只允许对应原计划一次更新 |
| 取消、原请求未知或活动生成 | 保留取消；宿主活动媒体检查拒绝修改；不新提交或自动核对供应商 |
| 文件写入、进程退出、SQL 发布失败 | 原 SQL workspace 权威不变；完整未引用对象只作为候选，不执行、收费或清理原件 |
| 待用／consumed 确认 | 待用确认失效；consumed 历史保留且不恢复为新授权 |

Core 无 SQL/Redis/远程调用。新增成本为当前有界 state 与 artifact 的一次编译、固定一次完整历史文件写入；沿既有导演准入、总超时和 workspace 对象发布预算执行。SQL 操作复用宿主会话锁及有界审批清理，没有新增在线轮询或逐镜头查库。本次不宣称十万并发容量认证。

## 验证

`tests/test_v6_storyboard_revision.py` 11 项使用实际编译器及本地文件：新增／删除／排序、staging/beats/接续编译、Take/paid 身份和原文件保留、临时移除角色后准确恢复、删除镜头恢复后的版本下界、模型布尔不能开启替换、模板／原片／坏 DAG 拒绝、字节／历史数量边界、两个并发原版本只一胜、归档冲突／发布失败／状态写入失败与重入。实际 `_next_take_version(floor=7)` 返回8，旧 `a_v7.mp4` 字节保持。实际 ObjectStore portable snapshot 验证历史 .snapshot SHA/字节不变，以及原媒体仅在 manifest、没有本地副本时依然保留完整引用。

联合 run view、continuation scope、最终 V6 协议共21项通过；私有日志 `.data/source-migration/v6-storyboard-revision.log`。生产服务、真实供应商及最终 DSH SQL 发布路径的证据由总维护验收补齐，不把本地编译测试算作线上发布成功。

## 模板/融合的准确既有镜头修订

同一宿主 envelope、原 hash/version、文件锁、不可变旧快照和 SQL workspace CAS 现在按原 blueprint 选择语义：`free_create` 为 `replace_all`；其他模板及融合为 `patch_existing`。实际状态保存 `storyboard_revision_scope={semantics,shot_ids}`，工具返回 `storyboard.scope`。模型不能选择绕过校验的模式；输入身份/预算/队列不增加。

patch 只接受 1..GENERATION_SCOPE_TARGET_LIMIT 条准确既有 ID，重复/未知 ID、坏依赖图、无效时长、改变槽位及新增/移除原片映射在写归档前拒绝。未知 ID 错误给出当前有界允许列表，不按位置猜测、不丢掉超出条目。既有 source_clip_local/source_clip_asset_id/uploaded_clip_url、segment、原槽位绑定和精确参考版本保留；不查当前模板/角色目录。布局写入命中镜头的 shot_spec.staging_bible，避免全局布局改变未命中镜头的下次编译。未命中 video_shot 保持逐字段相等，包括其 Take、选中项、状态与提示词；没有对全部镜头调用 timing/recompile。

命中镜头重新编译导演字段并变为 pending，其旧 Take/付费身份全部保存在不可变整状态快照；新活动项清除旧输出/回执派生字段并继承 Take 版本下界。后期输出失效，当前剧本概要和时间轴按完整现有镜头集合更新；原片媒体字节不改。SQL 创作确认及 pending/approved 费用确认仍与 workspace 发布同事务失效；consumed 和原供应商事实不改。

恢复边界沿前表：原 hash/CAS/取消冲突均不发布，重放同 task/revision 不增归档，发布失败保留旧权威。该分支 0 新 SQL、0 Redis、0 供应商/模型请求，只有既有有界本地编译与归档成本。

新增验证：核心 `test_v6_storyboard_revision` 14 项通过，新增 template/blend 保留、未知 ID/原片变化/槽位/图错误拒绝；日志 `v6-storyboard-existing-patch.log`。真实隔离 SQL+受限 CLI+对象文件 `check_v6_storyboard_existing.ExistingStoryboard` 2 项通过（5.973 秒），核验原片字节、旧 paid task/Take 归档、未命中镜头逐字段相等、segment 原值、SQL 确认失效与重放单档。模型回执明确注入，不是云端能力证明。首轮夹具误用 sync 签名失败保留在 `v6-storyboard-existing-integration.log`；修复夹具后的证据是 `v6-storyboard-existing-integration-retry.log`。
