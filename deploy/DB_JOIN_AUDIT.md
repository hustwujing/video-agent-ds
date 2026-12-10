# 运行期连表与子查询审查

审查日期：2026-12-11。范围为 `api/`、`shared/`、`dsh-worker/`、`edit-worker/` 的 Python 运行代码；`scripts/migrate_final_protocol.py` 的停写迁移 SQL 单独列出。

## 结论

当前运行路径没有跨业务表 `JOIN`，也没有 `JSON_TABLE`。素材搜索、精确引用、导演领取、媒体领取、消息准入、模型鉴权、停止检查、首页结果和历史状态均使用单表索引查询，再对配置上限内的结果做应用内组装。

`GET /runs` 与 `GET /files` 使用 `conversation_workspace_files`，按 `(conversation_id,is_deleted,path,id)` 游标读取。权威 `conversations.workspace` 与该投影在 API 复制、导演工具提交、媒体完成和回执修复的原事务同步更新；迁移对所有未删除对话重建并核对 JSON 条目总数。

## 同表子查询

在线领取不再做活动任务相关计数。导演使用 `director_owner_queue/director_conversation_queue/director_queue_usage`；媒体使用 `media_owner_queue/media_owner_usage/media_job_queue/media_queue_usage/media_resource_usage`。账号、队首、跨生成／剪辑占用及沙箱占用都在原状态事务维护，候选读取固定 `MEDIA_CLAIM_SCAN_LIMIT`。

## 离线脚本

环境尚未正式上线，旧版本兼容回填和分散迁移入口已删除。仓库只保留最终停写迁移；其中允许关联回填、聚合和相关一致性核对，因为它只在新数据库、全部写者停止、维护屏障和完整备份下执行，不进入 API/Worker QPS。迁移自身的 Python 缓冲和 workspace 处理仍按稳定主键分页。

## 素材路径

- Milvus 返回有界 item id 后，MySQL 只做 `material_items.id IN (...)` 单表回读。
- 任务引用直接保存 conversation_id 和精确 item/version；删除对话不再通过 turns/media_jobs/approvals 子查询寻找引用。
- 包内文件由 `material_item_files(item_id,item_version,is_deleted,file_seq,id)` 分页，不再 `JSON_TABLE(material_items.file_index)`。
- Indexer 通过 change id、精确版本唯一键和搜索投影分页，不在远端调用期间持有 MySQL 连接或锁。

## 上线观察

部署后观察 MySQL 连接占用、锁等待、慢查询、API P95、导演／媒体最老 deadline、投影对账、Indexer applied revision lag 和 Milvus P95。运行路径出现新的 JOIN、无界 COUNT、OFFSET 或循环查库时，必须在合并前补充索引、最坏行数、并发说明和故障测试。
