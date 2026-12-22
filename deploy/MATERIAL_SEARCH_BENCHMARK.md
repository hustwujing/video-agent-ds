# Milvus 10 万素材检索验证

验证日期：2026-12-10。环境为单机 Milvus Standalone 2.6.28（历史三容器架构，已退役，测量结果不可直接套用到当前双容器架构），数据和容器根目录均在数据盘；Milvus 容器未设置 CPU／内存上限，因此结果用于证明实现余量，不是公司生产集群 SLA。

数据集包含 100000 条中文 BM25 文档，每条有主键、item/version、标题、中文检索正文、kind/readiness/has_audio、热度和小型 JSON payload。使用 `SPARSE_INVERTED_INDEX + BM25 + chinese/jieba analyzer`，500 条一批写入，Strong consistency 查询。

| 指标 | 结果 |
| --- | ---: |
| 10 万文档建库并 flush | 44.24 秒 |
| 顺序查询 P50 | 2.60 ms |
| 顺序查询 P95 | 3.83 ms |
| 32 并发、1000 次查询吞吐 | 2605.4 QPS |
| 32 并发 P50 | 10.42 ms |
| 32 并发 P95 | 20.94 ms |
| 32 并发最大值 | 34.74 ms |

真实迁移数据另做协议验证：277 个当前素材生成 291 条搜索文档，从 MySQL 一致性快照到 collection、alias、checksum 和 usage 核对共 4.409 秒；新增、X→Y 更新和软删除三个连续 revision 均在 Indexer 周期后精确可见，删除后文档数恢复 291。

2026-12-11 V3 上线后又对实际 revision 166（292 文档）执行应用路径压测。原实现每次检索前读取两次 MySQL，32 并发时先撞数据库连接门；改成每进程缓存 SQL-fenced、不可变 collection 指针 2 秒后结果如下：

| 实际应用路径 | 结果 |
| --- | ---: |
| 单账号连续 30 次 HTTP 素材搜索 | 30/30 HTTP 200 |
| 32 并发、1000 次 | 1141.3 QPS，错误 0，P95 40.70 ms |
| 64 并发、2000 次 | 1595.7 QPS，错误 0，P95 75.61 ms，P99 108.33 ms |

线上配置据此调整为 `CLUSTER_LIBRARY_SEARCH_RPS=1000`、`CLUSTER_LIBRARY_SEARCH_BURST=250`、`CLUSTER_LIBRARY_SEARCH_CONCURRENCY=64`、`LIBRARY_SEARCH_STATE_CACHE_SECONDS=2`。集群额度按 2 API + 3 DSH 向下均分；短缓存不改变 MySQL 权威，最终素材绑定仍读取精确 item/version。生产公司 Milvus 集群扩大到 10 万素材后仍需按相同查询分布复测中文相关性、P95、错误率和资源配额。
