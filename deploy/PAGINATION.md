# 列表分页与浏览器缓存

所有可浏览资源集合有服务端单页上限，前端只在用户翻页时请求下一页，换页替换当前列表，不自动遍历全部历史。配置 LIST_PAGE_SIZE 默认 24、LIST_MAX_PAGE_SIZE 默认 100、LIST_MAX_PAGE 默认 1000000；无效页码和超大单页请求返回 422。

| 列表 | 服务端接口 | 页面行为 |
| --- | --- | --- |
| 会话／项目 | GET /api/conversations?paged=1&page&page_size&cursor | 前端优先用 created_at＋id 游标翻页，相同时间仍按 ID 稳定排序；当前打开会话不因翻页丢失。首页近期卡片提供“浏览全部项目”入口 |
| 旧会话链接 | GET /api/conversations/{id} | 单条读取带归属校验，直接打开不在第一页的会话，不先下载其他页面 |
| 历史方案 | GET /api/conversations/{id}/runs?paged=1&page&page_size | SQL JSON_TABLE 仅返回本页方案 ID，不把完整 workspace 取回 Python 再切片 |
| 附件／工作区文件 | GET /api/conversations/{id}/files?paged=1&page&page_size | 两类各最多 page_size 条；任一还有数据就显示下一页；工作区引用只取本页 JSON 路径，下载／外传仍按原文件 ID 或路径 |
| 模板／角色参考目录 | GET /api/studio/catalog?page&page_size&q&kind | 搜索、分类由服务端作用于完整目录，切条件回第一页；CLI 在输出 JSON 前截取本页，不将整库传回 API／浏览器 |
| 剪辑预设 | GET /api/studio/presets?paged=1&page&page_size | 当前页预设按需替换，已选择的 preset_id 不因换页被改掉 |
| 素材馆 | GET /api/library/items?page&page_size&q&kind&readiness | 保留原分类、搜索、筛选和页码功能；页大小读取服务端配置，修改筛选从第一页开始 |
| 上传记录 | GET /api/library/uploads?page&page_size&q&status&mine | 默认查看自己的记录，可检索与切换范围；失败详情和示例链接保留 |
| 单素材文件 | GET /api/library/items/{id}/files?page&page_size | 单素材详情只带首批文件，后续独立翻页；SQL JSON_TABLE 不把整份 file_index 传回 Python |
| 单素材更新记录 | GET /api/library/items/{id}/history?page&page_size | 与文件清单分别翻页，不重复加载全部详情 |
| 示例包清单 | GET /api/library/examples?page&page_size | 返回受限 items 和翻页元信息；页面内五种固定格式的下载入口直接按类型请求，不依赖一次加载完整集合 |
| 同步节点 | GET /api/library/sync-status?page&page_size | 节点列表分页；在线总数另行聚合，不能以当前页节点数充当集群部署数 |
| 仍被引用的版本 | 同接口 references_page 参数 | 版本引用单独分页，保留当前节点页；内部 GC 仍检查完整引用集合，绝不按展示页清理 |
| 消息历史 | GET /api/conversations/{id}/history?tail=1；before=序号；after=序号&window=1 | 默认加载最近 EVENT_BATCH_SIZE 条事件，更早和稍后的消息分别按游标获取，不自动从头读完；历史视图不倒退实时 cursor |

普通新接口返回 items、page、page_size、has_more、next_page；有总量的接口另返回 total。会话有 next_cursor，文件接口保留 assets／workspace 两个集合，目录保留 results。单条素材详情的 file_index／upload_history 只带首批数据及各自分页信息。旧的未带 paged 参数的数组形状也有单页上限，不保留“无参数取全部”的漏洞。

消息窗口按实际事件序号分页，附带该页必需的提问／轮次上下文，以及最近窗口中当前活动任务和待确认请求。历史轮次使用当前终态，避免只读到一半旧事件就错误显示“正在排队”；在旧消息页仍可查看当前任务状态。长时间离线后最多连续补 BROWSER_HISTORY_CATCHUP_PAGES（默认 3）页，积压更大则重建最近窗口，旧内容仍可按需查询。

浏览器最近消息窗口由 BROWSER_HISTORY_MAX_ITEMS（默认 400）限制，方案详情缓存 BROWSER_RUN_CACHE_LIMIT（默认 4），保留完整历史／方案的会话数 BROWSER_TAB_CACHE_LIMIT（默认 3）；其他会话只保留当前列表的元信息，重新打开再恢复。等待提交的内容暂不回收，但自动等待数另受 BROWSER_WAITING_MESSAGE_LIMIT（默认 3）限制，超出提示手动重试，草稿保留。实时事件及辅助回执映射有回收预算，不能随打开时间一直增长。

分页限制返回量与客户端缓存，不保证所有数字 offset 查询都是恒定成本，也不替代 SQL 连接预算。单条方案详情、参数中的有限选项、标签和附件属于一条资源的数据，不伪装成全库列表接口；其大小仍受素材元信息、消息／附件及对应任务配置约束。

验证：tests/check_pagination.py 使用未提交的真实 SQL 事务构造 67 个同时间会话、67 个方案、134 个工作区文件、67 个附件及记录、451 条消息，逐页检查完整性、稳定排序、终态和权限，最后全部回滚；tests/check_pagination_client.cjs 验证按需加载、换页替换、旧链接直接打开、查询条件重置、查看旧消息不改变实时游标、同步总数独立于当前页。
