# 列表游标与浏览器缓存

所有可浏览集合都有服务端单页上限，并使用不可伪造语义的 opaque cursor 继续读取；API 不再接收页码，不生成 SQL `OFFSET`。前端为了易用仍显示“第 N 页”，其 N 只对应浏览器内的游标栈，不能越过尚未读取的页面随机跳转。默认 `LIST_PAGE_SIZE=24`、最大 `LIST_MAX_PAGE_SIZE=100`；游标错误或超大单页返回 422。

| 列表 | 稳定排序／游标 | 说明 |
| --- | --- | --- |
| 会话 | `created_at DESC,id DESC` | 深链接直接按 ID 读取；当前打开会话不因翻页丢失 |
| 历史方案 | `path DESC,id DESC` | 来自 `conversation_workspace_files`，不展开 workspace JSON |
| 附件／工作区文件 | `name,id` 与 `path,id` 两个独立游标 | 任一集合未结束时仍可继续；已结束集合不重复读取 |
| 模板／角色目录 | 有限 Milvus 候选内的 opaque 排名游标 | 条件变化清空游标栈；候选总数受配置限制 |
| 剪辑预设 | `material_search_documents.id` | 详情从精确 item/version 读取 |
| 素材馆无关键词列表 | `mtime DESC,id DESC` | kind/readiness 使用对应覆盖索引 |
| 素材馆关键词列表 | 有限 Milvus BM25 候选内的 opaque 排名游标 | MySQL 只按当前页 item id 批量回读 |
| 上传记录／素材历史 | `ctime DESC,id DESC` | 文件名前缀和状态筛选在游标前生效 |
| 素材文件 | `file_seq,id` | 详情只返回首批，后续独立加载 |
| 示例包 | `kind,id` | 固定下载入口也保留独立单资源 API |
| 业务服务同步状态 | `service,node,id` | 在线总数另行聚合，不能用当前页条数代替部署数 |
| Indexer 状态 | `node,id` | 两个相同配置实例只用随机进程观察键 |
| 精确版本引用 | `active_count DESC,id DESC` | 仅用于展示；GC 始终按目标 item/version 精确查询 |
| 消息历史 | `seq` 的 `tail/before/after` | 历史浏览游标与实时 SSE cursor 分离 |

普通列表返回 `items/page_size/has_more/next_cursor`；文件接口返回 `assets/workspace` 及两个 next cursor；目录保留 `results` 字段。单条素材详情中的文件、上传历史和逐服务同步状态各有自己的 next cursor。服务端游标编码只承载稳定排序键，解码后再次验证数量、类型、范围和时区。

浏览器最近消息窗口由 `BROWSER_HISTORY_MAX_ITEMS` 限制，方案缓存由 `BROWSER_RUN_CACHE_LIMIT` 限制，完整会话缓存由 `BROWSER_TAB_CACHE_LIMIT` 限制。长时间离线只自动补 `BROWSER_HISTORY_CATCHUP_PAGES` 页，积压更大时重建最近窗口；旧记录仍可按需读取。待提交草稿不因换页清除。

验证入口：`tests/check_pagination.py` 在隔离 MySQL 中检查同时间排序、无重复／无遗漏和权限；`tests/check_pagination_client.cjs` 检查所有浏览器游标栈、筛选重置、独立子列表、旧会话直达及历史游标不倒退。
