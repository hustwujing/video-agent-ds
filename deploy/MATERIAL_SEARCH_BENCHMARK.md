# Milvus 10 万素材检索验证

验证日期：2026-12-10。环境为单机 Milvus Standalone 2.6.28（etcd、MinIO、Milvus 三容器），数据和容器根目录均在数据盘；Milvus 容器未设置 CPU／内存上限，因此结果用于证明实现余量，不是公司生产集群 SLA。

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

应用默认 `CLUSTER_LIBRARY_SEARCH_RPS=20`、`CLUSTER_LIBRARY_SEARCH_CONCURRENCY=8`，远低于这次单机结果。生产部署必须在公司 Milvus 集群上复测中文相关性、P95、错误率和资源配额；客户端限额只用于保护系统，不代表集群容量。
