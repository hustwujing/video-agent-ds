# 集中素材库

管理入口为 `library.html`，复用现有登录。支持分类卡片、名称／场景／标签检索、状态筛选、分页、文件清单、ZIP 上传与下载、删除和同步状态。登录用户可浏览下载；上传者可替换、删除自己的素材；`XIAOBAI_LIBRARY_ADMIN_USERS` 中的用户名可管理全库。系统共享资源只允许管理员替换，不允许直接删除。

元信息在 MySQL 的 material_items；每个素材包及预览图以内容哈希写入 BOSS。material_releases 保存不可变完整版本清单，material_state 记录当前发布版本。删除是从新版本下架；旧 BOSS 包与发布清单保留，支持正在运行和历史方案恢复。素材包更新、发布版本及删除在同一数据库事务提交。

## 初始化与发布

```bash
service=api source shared/configure.sh
.venv/bin/python scripts/migrate_materials.py
.venv/bin/python scripts/import_materials.py --source templates
```

初始导入以一个原子版本发布 7 个视频模板、133 个角色／小队和 2 份共享资源。再次运行导入会拒绝覆盖已有库。上传支持下载得到的 `library.json + files/` 包，也支持包含一个 manifest.json 及其配套文件的旧版目录 ZIP。SQL 保存元信息与文件清单，BOSS 保存完整 ZIP。上传者需保持实体 ID 与目录标识稳定；同标识上传是版本更新。

先运行一次 `shared.material_sync.sync_once()` 验证完整镜像，再设 `XIAOBAI_LIBRARY_SYNC_ENABLED=1`，重启 API、DSH 和媒体服务。API／媒体服务也同步镜像，以支持它们的模板预览、编译与素材处理。所有同类型进程配置相同，不配置实例编号。

## 同步、任务引用和清理

每个进程启动一个后台线程，完成一轮后等待 LIBRARY_SYNC_SECONDS 再检查。一个线程不重入；同机所有进程共用非阻塞文件锁，发现上轮或其他进程正在同步则跳过，下一周期再试。不同机器同步各自镜像。

下载到临时目录 → 检查 ZIP 大小、路径、CRC 与完整包 SHA-256 → 按数据库元信息恢复目录 → 生成 catalog_index.json → 检查 JSON、目录和实体引用 → 目录 rename → current 符号链接原子替换。任一步失败都不切换当前版本。上传包不会作为 Python 代码执行。

material_task_refs 持久保存 turn、media 和 approval 的版本绑定；后台任务继承导演轮次的版本，媒体完成后的接续轮次继续继承。等待上游的媒体任务即使没有 Worker 租约，仍按 status=queued/running 计为占用。审批等待确认也保留版本。已有方案通过 conversations.library_revision 恢复原版本；缓存已清理时可根据历史发布清单重新拉取。

清理旧目录同时要求：非 current；MySQL 中没有排队／运行任务或待确认审批引用；本机没有进程持有该目录的共享文件锁。最终删除决策与新增任务引用通过 material_state 行锁串行；本机读取者通过 flock 保护。Worker 崩溃后本地锁自动释放，但 SQL 中尚未结束的后台任务仍会保留版本，不按进程存活或租约是否为空误删。BOSS 历史包不会随本机缓存清理删除。

## 配置

全部数值参数的默认值、范围和含义见 CONFIGURATION.md 的“集中素材库”。常用值：LIBRARY_SYNC_ENABLED=0（初始导入前）、LIBRARY_SYNC_SECONDS=60、LIBRARY_MAX_PACKAGE_BYTES=512 MiB、LIBRARY_MAX_EXPANDED_BYTES=2 GiB、LIBRARY_MAX_RELEASE_BYTES=8 GiB、LIBRARY_MAX_FILES=10000、LIBRARY_METADATA_BYTES=2 MiB、LIBRARY_PREVIEW_BYTES=8 MiB。

额外字符串参数：XIAOBAI_LIBRARY_CACHE_ROOT 默认 `.data/material-library`，必须为同一文件系统中的可写目录以支持原子替换；XIAOBAI_LIBRARY_BOS_PREFIX 默认在现有 BOSS 前缀后加 `/library`；XIAOBAI_LIBRARY_ADMIN_USERS 是逗号分隔的管理员用户名。BOSS 桶与凭证复用现有存储配置，不写入 Git。

tests/check_material_library.py 验证真实数据库／BOSS 的上传、检索、权限、下载、原子切换、非重入跳过、无租约后台任务引用、进程读取锁、旧版回收与恢复、校验失败不切换；不调用付费生成。浏览器回归覆盖桌面／移动布局与上传删除全链路。
