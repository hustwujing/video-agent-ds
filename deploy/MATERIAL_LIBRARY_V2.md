# 10 万级素材库与 Milvus 索引

## 权威边界

- MySQL：素材当前投影、不可变 item version、revision change log、Milvus 文档关系、对话／任务精确引用和 usage 计数。
- BOSS：不可变 ZIP、预览图及原始大图／音频／视频。
- Milvus：当前可发现素材的中文 BM25 派生索引，可全部从 MySQL 重建。
- 每个业务进程：独立 `cache-state.sqlite` 与按需包目录，只在任务真正引用 `(item_id,item_version)` 时下载。

项目不再生成整库目录、`catalog_index.json`、SQLite/FTS 搜索库或 Typesense 索引。Fit Check 只重排 Milvus 已召回的有限候选，负责模板负边界和意图冲突，不执行本地全文召回。

每个 Plan／媒体任务的精确视图自动包含 `platform`、`shared_assets`、用户选择素材及其蓝图角色／小队成员依赖闭包。集中素材模式禁止回退旧 `templates/` 或实验 `library/`；完整入口审查见[素材库运行链路审计](MATERIAL_LIBRARY_RUNTIME_AUDIT.md)。

## 数据模型

所有新业务表统一使用无业务意义的 `BIGINT AUTO_INCREMENT` 聚簇主键，业务标识单独唯一索引，并包含 `is_deleted/ctime/mtime`。在线删除均为逻辑删除。

- `material_items`：当前版本、所有者、BOSS 引用、当前搜索文档数与摘要。
- `material_item_versions`：不可变完整描述，唯一键 `(item_id,item_version)`。
- `material_item_files`：按版本分页读取包内文件，不使用 `JSON_TABLE`。
- `material_release_changes`：`id` 是增量游标，另保留 `(revision,change_seq)`。
- `material_search_documents`：当前 `doc_key → item/version/hash` 投影，写入 Milvus 前可校验冲突。
- `material_release_state`：当前 revision、素材数、搜索文档数、kind 计数和异或摘要；素材馆无需扫描 10 万行做统计。
- `material_task_refs`：自包含 `conversation_id/ref_type/task_id/item_id/item_version/active`；父任务终态在原事务释放。
- `conversation_material_refs`：对话长期固定版本。
- `material_version_usage`：快速计数投影；精确引用表是可审计真相，Indexer 使用持久自增游标和固定批次逐版本核对，整轮完成后才更新时间水位。

## 两个相同配置的 Indexer

测试与生产都部署两个 `material-indexer`。两者没有应用实例编号、没有实例专属额度，读取完全相同配置；进程随机 token 只用于数据库临时租约。

```text
上传/修改/软删除（MySQL 同一事务）
  → item version + search projection + release change
  → 两个 Indexer 竞争 material_search_index_state 租约
  → 一个 leader 消费增量或周期性构建全量，另一个 standby
  → leader 异常后租约到期接管
```

首次没有可用 alias 时，Indexer 必须完成阻断式基准。API／Worker 启动等待 alias 追平；超时退出，不回退到 MySQL `LIKE` 或本地扫描。

## 基准、增量和重建

全量基准先在一个只读 repeatable-read 事务中按自增主键分页捕获 `doc_key/item/version/hash` 到数据盘的一次性临时 SQLite，随后立即释放数据库连接。临时库只用于限制 Python 内存，不参与检索，成功或失败后删除。描述按 `(item_id,item_version)` 唯一索引分批读取，远端 Milvus 写入期间不持有数据库连接或行锁。

```text
记录 base revision/change id
→ 创建版本化 collection
→ 分批写入固定 SQL 快照，旧 collection 继续服务
→ 校验数量、摘要和主键样本
→ 先切 alias，再用 SQL lease CAS 提交物理 collection 指针
→ 从起始 change id 追增量，成功批次 CAS 写公共 MySQL 游标
→ 旧 collection 过查询宽限后卸载内存，保留回滚数据后再删除
```

默认每 2 秒从公共 MySQL 的 applied_change_id 消费增、删、改，只更新受影响素材；每批 Milvus 写入及版本清理确认后按原租约/集合/游标 CAS 推进，未知结果不跳过。每 30 分钟按 SQL 当前版本核对逻辑数量／摘要、每 7 天重建全量。全量起始位置与数据来自同一快照，切换时原子写入 active/base/applied 游标，再追构建期间增量。schema v2 用版本化物理主键和版本上界删除隔离迟到写入，查询批查 SQL 当前键/版本/hash，后台持续回收旧行。失败候选不得覆盖当前指针，旧集合切换后及时卸载；详细恢复和容量矩阵见[增量与内存生命周期](MEMORY_LIFECYCLE.md)。

## X/Y 版本语义

- 对话首次选择素材 X 后保存 `(item_id,X)`。
- 同素材发布 Y 后，当前 Milvus 只发现 Y；旧对话继续使用 X，新对话选择 Y。
- 任务交接在同一 MySQL 事务中先复制精确引用，再释放父任务引用。
- 普通软删除只阻止新发现；已绑定 X 仍能从 BOSS 恢复。
- 版权／安全／隐私强制撤销由 `material_revocations` 覆盖历史版本，读取前再次校验。

## 本机缓存

完整包下载到 `package-staging`，校验 BOSS size/SHA256、ZIP 路径和展开限制后原子 rename。`cache-state.sqlite` 只记录缓存状态，不参与搜索；损坏时隔离旧库并从包目录重建。

清理同时满足：数据库不存在 active task ref、本地 `.lease` 可获得排他锁、超过热缓存 TTL 或容量高水位。对话保留但当前没有运行任务的版本可以按 LRU 删除本机副本，后续从 BOSS 精确恢复；MySQL 元信息和 BOSS 原件不删除。

## 素材馆状态

素材卡片保持简洁。点开具体素材显示中央索引 revision、两个 Indexer 的在线／leader／standby／building 状态，以及每个 API、导演、生成、剪辑进程观察到的 revision 和该 item version 的 `not_cached/downloading/ready/error`。不建立“素材数 × 进程数”全矩阵，只在实际缓存某包时稀疏上报。

## 查询和压力边界

- change log：`idx_material_change_cursor(is_deleted,id)`，每批默认最多 500 行；最坏扫描到本批最后 id，不回扫历史。
- 精确版本：`uk_material_item_version(item_id,item_version)`，每个文档一次唯一索引定位；单批最多 500 对。
- 当前搜索关系：`uk_material_search_doc_key` 或 `idx_material_search_item(item_id,is_deleted,id)`；单素材最多配置值 5000 条。
- 清理复查：`idx_material_task_item(item_id,item_version,active,is_deleted,id)`，只查目标版本并 `LIMIT 1`。
- 素材馆无关键词列表：按 `material_items` 的 `is_deleted/kind/readiness/mtime/id` 覆盖索引分页；关键词走 Milvus，MySQL 只按返回的有界 id 集合回读。
- Indexer 两副本最多一个执行写入；远端调用不占 MySQL 事务。需要 DBA 参与的只有正式环境停写迁移和未来大表 DDL，不需要为日常增量请求 DBA。

## 直接迁移

环境尚未正式上线，不保留 V1 运行协议。当前素材表已是版本化最终结构；本轮从源数据库完整备份并恢复到一个新数据库，在新库执行 `scripts/migrate_final_protocol.py`，直接增加最终调度、workspace、SSE、引用对账水位和游标索引。源数据库、备份和目标库均保留；任何原列摘要、数量或投影不一致都阻止切换。

部署顺序固定为：确认 queued/running、有效租约、provider 在途和 sandbox cleanup → 停 API、导演、生成、剪辑、Indexer 与网关 → 备份 MySQL／环境文件／当前代码 → 把备份恢复到空的新数据库 → 在新库执行 `scripts/migrate_final_protocol.py` 并核对原列摘要 → 将正式配置切到新库 → 安装最终 systemd 单元 → 启动两个相同配置的 `material-indexer` → 等待 SQL 指针 revision 追平 → 启动 API/Worker → 发布不可变前端并切换 Nginx root。业务服务不能先于首次基准对外 ready。

完整控制参数见 [CONFIGURATION.md](CONFIGURATION.md)，Milvus 地址、凭证和测试 Standalone 见 [SERVICE_CONFIGURATION.md](SERVICE_CONFIGURATION.md)。
10 万中文 BM25 的建库、顺序延迟和 32 并发实测见 [MATERIAL_SEARCH_BENCHMARK.md](MATERIAL_SEARCH_BENCHMARK.md)。
