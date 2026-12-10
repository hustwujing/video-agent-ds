# 图片／视频子路径预览

线上页面部署在 `/updream-video-agent-ds/`。媒体事件原先保存 `/api/conversations/.../assets/...`，浏览器会把它解析到站点根目录，绕过应用子路径；前端的文件端点校验也会拒绝这个地址。因此 BOSS 对象存在、签名 Range 请求正常时，历史图片和视频仍可能同时预览失败。

新事件统一保存 `./api/conversations/.../assets/...`。部署迁移 `scripts/migrate_media_urls.py` 会直接把 `conversation_events.payload` 和 `turns.payload` 中的旧地址改成相对地址；项目尚未正式上线，不保留旧地址兼容分支。迁移可重复执行，完成后要求旧地址计数为零。

对 tongxi 最近三个有产物的对话执行了只读核对：69 条资产／工作区记录对应 31 个唯一对象，BOSS HEAD 大小全部匹配；图片和视频签名 Range 请求均返回 206。该问题属于应用路径协议，不是对象丢失。

`tests/check_media_subpath.py` 通过真实 Nginx 子路径和浏览器验证迁移后的图片、视频请求始终落在应用前缀内。部署前备份待改 JSON 行；部署时暂停 API 和 Worker、执行迁移、发布新的不可变前端目录，再启动服务。部署后使用临时数据和 tongxi 的现有记录验证图片、视频、Range、下载和全屏预览。
