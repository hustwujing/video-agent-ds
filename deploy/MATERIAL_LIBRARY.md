# 集中素材库

管理入口 library.html 复用现有登录，提供分类浏览、关键词／状态筛选、分页、详情、ZIP 上传下载、软删除、上传记录及逐进程同步状态。

## 权限与软删除

修改／替换和删除严格限定原上传者，管理员及默认管理模式均不能绕过 owner_id 校验；系统迁入素材 owner_id 为空，作为只读资源。后端在上传写入 BOSS 前校验，发布事务内再次校验以防竞态；列表和详情返回相同 can_manage，前端隐藏无权限操作，详情显示只读原因。

越权返回 403，明确说明“只能修改／删除自己上传的素材”、原上传者或系统只读原因。修改拒绝还提示通过变更素材标识创建副本；上传记录保存同一权限错误。LIBRARY_DEFAULT_ADMIN=1 仅保留默认查看全库上传记录的能力；设 0 后该能力由 XIAOBAI_LIBRARY_ADMIN_USERS 名单控制，不影响归属限制。

删除仅设置 material_items.deleted_at，不物理删除素材行、BOSS 素材包、预览或历史版本。新版本不再展示被删除素材，正在运行的任务仍使用原版本。本机无引用旧缓存的物理回收与素材库软删除是两个不同操作。

## 存储与溯源

MySQL material_items 保存完整元信息、标签、文件清单、包引用、首次上传者、最近更新者、创建和更新时间。material_upload_history 记录每次成功上传／替换的操作者姓名快照、版本和时间；账户删除后姓名仍保留。迁入的旧素材标为“系统迁入”。API 时间使用 UTC 标记，浏览器按本地时间显示。

BOSS 保存内容哈希命名的 ZIP 和预览；material_releases 保存不可变完整版本清单，material_state 指向最新发布版本。元信息、版本发布、成功上传记录在同一个事务提交。

## 上传校验、记录与示例

上传采用同步校验，校验完才返回成功。文件名、操作者、大小、处理状态、错误原因和时间保存在 material_upload_attempts；失败也有记录。GET /api/library/uploads 支持 page、page_size（1–100）、q（文件名／上传者）、status、mine 参数；默认查看自己的记录，管理员可查看全部。超过 LIBRARY_UPLOAD_STALE_SECONDS 未结束的记录显示中断及重传指引。

manifest 缺失、多个 manifest、字段缺失、JSON 行列错误、文件引用不存在、路径不安全、文件过大等会即时返回具体原因与修改方法。普通图片、视频、音频应在创作工作台直接上传。ZIP 的中文或多层外包装目录可接受，只要其中恰好有一个有效 manifest。

上传成功后前端清除旧分类／状态／分页筛选，定位到新素材，避免已入库却仍不可见。多个 ZIP 依次处理；失败保留错误信息。

material_examples 中保存视频模板、角色、小队、共享素材、适配规则五类示例的 BOSS 包引用。GET /api/library/examples 返回清单，GET /api/library/examples/{kind}/download 下载。示例包含填写说明和有效的目录结构；上传窗口、错误提示旁和失败记录均提供链接。修改示例时同时修改 manifest 的 blueprint_id／pack_id 与 library.json.slug，避免覆盖已有素材。

## 每进程独立镜像

每个 API、DSH Worker 和媒体 Worker 使用独立目录：XIAOBAI_LIBRARY_CACHE_ROOT/process-进程PID-随机标识。身份自动生成，不手工配置实例编号；所有同类型服务仍用完全相同配置。一机单进程、多进程及多机部署的缓存均互相独立。

每进程启动一个后台线程，完成一轮后等待 LIBRARY_SYNC_SECONDS。上一轮／本进程历史版本恢复仍持有同步锁时，本轮跳过顺延，不堆积刷新任务。不同进程的缓存与锁独立，不会互相挡住同步。

流程：读取发布版本 → 下载到本进程临时目录 → 校验 ZIP 路径／大小／CRC 与完整包 SHA-256 → 按 SQL 元信息恢复目录 → 生成 catalog_index.json → 检查 JSON、目录和实体引用 → 目录 rename → 本进程 current 链接原子替换。失败不切换。未变化的版本只做轻量检查；上传包不会作为代码执行。API 首次同步完成前健康检查返回 warming；Worker 首次镜像就绪前不领取任务。

同步状态逐进程记录服务类型、自动 PID、素材版本、最近检查、状态与错误，页面按集群部署数展示在线数量。点开具体素材时，用素材 revision 与各在线进程的 applied revision 比较，逐个展示 API、导演、生成和剪辑进程是否已经同步该素材；列表卡片不堆叠进程状态。缺少上报的配置进程单独提示。正常停止上报 stopped；超出三倍检查周期没有心跳则展示离线。旧主机聚合记录不参与新进程列表。该判断只做一次有界进程查询并在应用内组装，不创建素材数乘进程数的状态矩阵。

## 任务引用与旧缓存清理

material_task_refs 持久保存 turn／media／approval 的版本绑定。后台任务继承导演版本，结果接续继续继承；等待上游时即使没有 Worker 租约，queued/running 任务仍计为占用。待确认审批也保留版本。已有方案通过 conversations.library_revision 恢复原版本；本机缺少时从历史 SQL 清单及 BOSS 重新拉取。

清理本进程旧版本同时要求：非 current；SQL 没有活动任务／审批引用；本机没有读取锁。新增引用与最终删除检查通过 material_state 行锁串行。进程退出后的独立目录只有在原进程已不存在、所有版本均无持久任务引用且没有读取锁时才回收；不因 Worker 租约为空而误删。BOSS 历史文件不随本机缓存回收删除。

## 配置与初始化

数值参数完整含义见 CONFIGURATION.md。主要参数：LIBRARY_DEFAULT_ADMIN=1、LIBRARY_SYNC_ENABLED=0（首次导入前）、LIBRARY_SYNC_SECONDS=60、LIBRARY_UPLOAD_STALE_SECONDS=900。包／解压／完整版本大小上限分别为 512 MiB／2 GiB／8 GiB；文件数 10000、单 JSON 2 MiB、预览 8 MiB。

字符串参数：XIAOBAI_LIBRARY_CACHE_ROOT 为独立缓存的父目录，默认 .data/material-library；XIAOBAI_LIBRARY_BOS_PREFIX 默认在现有 BOSS 前缀后加 /library；XIAOBAI_LIBRARY_ADMIN_USERS 是关闭默认管理员模式后的额外管理员用户名。凭证复用现有 BOSS 配置，不提交 Git。

```bash
service=api source shared/configure.sh
.venv/bin/python scripts/migrate_materials.py
.venv/bin/python scripts/import_materials.py --source templates
.venv/bin/python scripts/build_material_examples.py
```

首次导入为一个原子版本，重复执行拒绝覆盖。迁移后启用同步并重启相应服务；每进程独立预热完成后才就绪。初始导入 7 个视频模板、131 个角色、2 个小队和 2 份共享资源。

验证覆盖真实 MySQL／BOSS 上传记录与示例、权限模式、软删除、原子切换、无租约任务引用、历史恢复、校验失败保留当前、两进程相同配置下的独立缓存／锁／心跳，以及桌面和手机浏览器操作。

## 导入与镜像的资源预算

导入集群并发由 CLUSTER_LIBRARY_UPLOAD_CONCURRENCY 控制；超限在鉴权／创建上传记录前返回 503 和 Retry-After，正文尚未进入临时目录。已进入接收的上传按 API_UPLOAD_SECONDS 限制接收时间。磁盘预检查 STORAGE_MIN_FREE_BYTES，缓存构建另受 LIBRARY_CACHE_MAX_BYTES 限制，绝不删除任务仍引用的版本腾空间。

元信息 LIBRARY_CATALOG_MAX_BYTES、条目 LIBRARY_MAX_ITEMS、路径 LIBRARY_PATH_MAX_BYTES、ZIP 目录表 LIBRARY_ZIP_DIRECTORY_BYTES、单包及整库辅助 JSON 总量 LIBRARY_ITEM_JSON_BYTES／LIBRARY_JSON_TOTAL_BYTES 均在 CONFIGURATION.md 解释。ZIP64／多卷包需要拆为较小普通 ZIP。超限会给用户或同步状态明确原因，保持旧 current，不会半份发布。

LIBRARY_TOTAL_CACHE_MAX_BYTES 默认 200 GiB，预检查本机缓存父目录所有独立进程副本，包含有任务引用而保留的已退出进程目录。达到预算时拒绝再构建，不因反复重启而无预算复制；各进程仍不共用素材缓存。并发预检查可能超出一个同时构建批次，实际硬隔离需要数据卷配额，不用删除在用旧版本代替。
