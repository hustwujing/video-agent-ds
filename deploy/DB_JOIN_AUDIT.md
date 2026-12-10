# 运行期连表与子查询审查

审查日期：2026-12-10。范围为 `api/`、`shared/`、`dsh-worker/`、`edit-worker/` 的 Python 运行代码；`scripts/` 中停写迁移／修复 SQL 单独列出。

## 结论

当前运行路径没有跨业务表 `JOIN`。素材搜索、精确引用、导演领取、消息准入、媒体账号额度、模型鉴权、停止检查、首页结果和历史状态均使用单表索引查询，再对有界结果做应用内组装。

仍出现两处 `JOIN JSON_TABLE`：

- `GET /api/conversations/{cid}/runs`
- `GET /api/conversations/{cid}/files`

它们只展开通过主键定位的一条 conversations.workspace JSON，不关联第二张业务表；返回有页大小上限。数据库仍需在每次翻页解析这一条 JSON，所以单个对话工作区异常膨胀时会增加该用户请求的 CPU，但不会把 10 万对话或素材相乘扫描。工作区本身受任务文件数、对象清单和 CLI 输出预算限制。若未来单对话工作区允许 10 万文件，应再把 workspace key 投影成独立分页表，而不是提高页大小。

## 同表子查询

媒体领取仍有两个 `media_jobs` 同表相关计数：账号 running 数和沙箱 running/cleanup 数。它们都使用任务表自身状态／owner 索引，且生成、剪辑有界队列默认分别最多 20，最坏候选范围受准入上限控制。导演 10 万活动队列已经迁移到两级投影，不使用这种形态。

## 离线 JOIN

`scripts/migrate_controls.py`、`shared/query_state_migration.py` 和 `shared/conversation_results.py` 保留停写窗口中的回填／校验 JOIN。它们不被 API 或 Worker 正常请求调用；部署时服务停止、先备份、执行后核对数量。历史结果 cursor 重建 SQL只用于一次性修复，首页读取使用 conversations 已存 cursor。

## 素材路径

- Milvus 返回有界 item id 后，MySQL 只做 `material_items.id IN (...)` 单表回读。
- 任务引用直接保存 conversation_id 和精确 item/version；删除对话不再通过 turns/media_jobs/approvals 子查询寻找引用。
- 包内文件由 `material_item_files(item_id,item_version,is_deleted,file_seq,id)` 分页，不再 `JSON_TABLE(material_items.file_index)`。
- Indexer 通过 change id、精确版本唯一键和搜索投影分页，不在远端调用期间持有 MySQL 连接或锁。

## 上线观察

部署后观察 MySQL 连接占用、锁等待、慢查询、API P95、导演最老 ready deadline、Indexer applied revision lag 和 Milvus P95。运行路径出现新的 JOIN、无界 COUNT、深 offset 或循环查库时，必须在合并前补充索引、最坏行数和并发说明。
