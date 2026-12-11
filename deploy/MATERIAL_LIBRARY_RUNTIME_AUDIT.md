# 素材库运行链路审计

本审计覆盖集中素材启用后的搜索、详情、精确版本视图、规划编译、后台任务、恢复、缓存与回收。目标是运行期不依赖旧整库目录，不把系统包缺失误报成用户素材缺失，并保持 X/Y 精确版本语义。

## 完整链路

```text
Milvus 搜索当前版本
→ catalog_get 定位 MySQL item/version
→ 对话首次固定精确版本
→ 自动固定蓝图角色／小队成员依赖闭包
→ 自动固定 platform 与 shared_assets
→ 任务继承对话精确引用并增加 active usage
→ 每进程按需从 BOSS 下载不可变包
→ 构建只含已授权版本的临时视图
→ Plan／生成／剪辑／查看在该视图内解析路径
→ 任务终态释放 active 引用，对话继续保留 exact version
```

## 运行入口结论

| 入口 | 素材来源 | 审计结论 |
| --- | --- | --- |
| API 目录／预设 | Milvus + MySQL 当前投影 | 不读取本地全文索引；关键词不回退 MySQL 模糊扫描 |
| 导演 catalog_get | MySQL 精确版本 + BOSS 包 | 详情返回后固定对话与当前 turn；同轮立即挂载包 |
| plan_init／plan_patch | task exact view | 自动包含 platform、shared_assets、蓝图、角色及小队传递依赖 |
| 媒体 Worker | media task exact view | 从对话继承相同 item/version；跨 Worker 只按 BOSS 摘要恢复 |
| API run view | conversation exact view | 自动固定全局运行包；旧对话仍使用首次固定版本 |
| 沙箱 input_refs | material: 逻辑路径 | 仅解析当前任务视图；未绑定路径明确失败，不读其他进程缓存 |
| 本地开发（同步关闭） | 仓库 templates | 仅 `LIBRARY_SYNC_ENABLED=0` 时保留；正式集中素材模式不可回退 |

## 本轮发现并修复

1. **全局运行包未进入精确视图**：此前只固定用户检索到的蓝图／角色，遗漏 `platform` 和 `shared_assets`，导致 Plan 在读取模型策略时抛出 `FileNotFoundError`，再被误映射为 `media_input_missing`。现在两包首次使用即固定到对话，任务继承同一版本；已有绑定走无锁快路径，不形成全局行锁热点。
2. **依赖闭包不完整**：蓝图 `referenced_character_ids` 和小队 `member_pack_ids` 只做上传时存在性校验，没有随任务固定。现在从不可变版本 descriptor 读取并有界遍历，传递依赖全部写入 `conversation_material_refs/material_task_refs` 和 usage 计数。
3. **旧目录回退可能绕过 X/Y**：Loader、Landlock、脚本输入和远程编辑仍保留旧 `templates/`／`library/` 读取分支。集中素材模式现在只允许 task view；旧目录仅供显式关闭同步的本地开发。
4. **系统缺包错误分类错误**：平台包缺失或损坏现在返回 `material_runtime_dependencies_unavailable`，同轮熔断，指导检查系统发布版本；不再要求用户上传原片。
5. **角色缺包静默退化**：显式 `char_`／`squad_` 引用未绑定时不再合成临时文字角色，改为 `material_reference_unbound`。
6. **缓存初始化依赖线程先后**：按需租包入口现在幂等初始化本进程 `cache-state.sqlite`，独立工具和启动并发不再因缓存目录尚未创建而报错。
7. **用户附件角色缺少稳定映射**：角色槽位内部曾只识别临时 `upload_id`，导演无法在一次调用中用公开 `asset_id` 指定上传角色。现在 `slots.{slot}.asset_id/asset_ids` 与顶层 `asset_ids` 同事务校验并由服务端转换，用户和模型都不接触内部 ID。

## 分布式与版本契约

- 同类型服务配置相同，无实例编号；进程随机 node 只用于短期状态上报和租约。
- platform/shared_assets 首次绑定 X 后，即使发布 Y，旧对话及其后台任务仍使用 X；新对话固定 Y。
- 每个 task view 是独立临时目录，同一 CID 的重叠读取不会相互删除。
- task view 只链接本进程缓存中 `(item_id,item_version,sha256)` 完全匹配的目录；Landlock 只放行这些链接目标且保持只读。
- 任务引用增加／继承／释放与父任务状态在 MySQL 短事务内完成。对话软删除按主键批次释放 active/retained 计数。
- 缓存可以驱逐没有 active task 的包；对话 retained 引用仍保留 MySQL/BOSS 真相，下次按精确版本重新下载。
- 强制撤销在每次下载前检查；普通软删除不破坏已固定旧版本。

## 规模边界

- 每个任务／对话引用受 `CONVERSATION_MATERIAL_REF_LIMIT` 限制。
- 依赖闭包受 `LIBRARY_REFERENCE_LIMIT` 限制并去重，循环引用不会无限遍历。
- 已固定全局包只做两个唯一 item 的无锁读取和两个对话引用等值读取；仅首次绑定时锁对应 item 行。
- 包下载由进程级文件锁、机器总预算和进程预算限制；远端下载期间不持 MySQL 事务。
- 在线视图不扫描 10 万素材、不生成整库目录、不使用 SQLite/FTS 搜索。

## 验证

- 真实 MySQL：全局包幂等绑定、active/retained 计数、X/Y、蓝图→角色依赖闭包、任务 continuation 与软删除回收。
- 文件系统：跨进程地址重写、精确包授权、碰撞拒绝、Landlock 只读和旧目录逃逸拒绝。
- 真实线上包隔离编译：`platform@2 + shared_assets@2 + 华强买瓜@1 + 豆包@1 + 大肥鱼@1` 成功生成 8 镜方案，8 个原片切片全部解析，无用户上传附件。
- 显式付费真机：多包 Case 与“用户上传视频 + 用户上传角色图”换角重拍均实际生成 7 秒、1280×720、210 个视频包的最终可播放视频；验收按 job result 指向的最终 `shot_*_v1.mp4` 过滤，不会误用源视频或静音中间件。
- 静态架构门：集中素材模式不得启用旧 library fallback；运行错误不得把系统依赖缺失映射成用户素材缺失。

保留的兼容代码只有同步关闭时的仓库模板开发模式、运行状态中的 `repository:/templates/` 逻辑地址编码，以及不存在就跳过的旧上传缓存加速；它们不参与集中素材搜索或越过精确视图读取。
