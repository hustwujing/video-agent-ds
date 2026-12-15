# Milvus 校验调用边界

安装的 SDK 在 QueryIterator 初始化内部调用 DescribeCollection 时丢弃 timeout。隔离 gRPC 复现：显式 0.2 秒超时，第一次 describe 有期限，第二次无限期，0.8 秒后仍阻塞。不能仅补传 query_iterator(timeout=...) 宣称已修复。

完整 checksum 校验在只读子进程中执行，总墙钟沿用 LIBRARY_INDEX_OPERATION_SECONDS（默认 300 秒），包含 SDK 导入、初始化、所有分页和关闭。原 leader 租约必须大于该期限；MySQL 的原租约 CAS、唯一候选 collection、完整数量/摘要校验和发布顺序保持。超时终止子进程组，父进程 SIGKILL 由 PR_SET_PDEATHSIG 回收；异常不能返回伪造的空集合成功。失败只读请求可以在下一轮重新读取，不重建或发布未验证候选。

每个 Indexer 同步最多一个校验子进程，旧 leader 在原期限内回收，同角色配置一致。每页沿原 LIBRARY_INDEX_AUDIT_BATCH_SIZE，结果/错误输出最多 64 KiB；子进程地址空间限制 4 GiB（不是实际 RSS），BLAS/OpenMP 数值线程固定为 1，不改变父环境。1 GiB 地址空间在真实 SDK/gRPC 夹具中不能正常初始化，已保留失败证据；采用最终限制后正常与故障路径均须重新通过。实际 RSS 和小规模校验成本单独验证，不冒充十万用户容量认证。

SDK 连接显式使用 LIBRARY_SEARCH_TIMEOUT_SECONDS。健康查询改为 get_server_version，返回固定大小信息，不再枚举所有 collection；用户检索仍复用每线程客户端和原准入。alias 操作和写入 SDK 的隐式重试仍属后续审计范围，本次不宣称所有 Milvus 调用均有总墙钟隔离。

同一个真实隔离 collection、相同两份文档各读取三次：直接 SDK 为 81/200/200 ms，隔离子进程为 486/596/610 ms，子进程峰值 RSS 113.96 MiB。代价是后台校验每次约增加 0.4 秒启动开销，不增加用户检索的进程数；单 leader 串行执行、总期限和原发布 CAS 保持。本测试仅证明该小规模负载下的代价与回收，不代表大集合吞吐或十万用户容量验证。

本增量无新表、SQL、Redis、配置项或前端变更。合并 SQL 有界改造后，逐条复核 material_search 中原 SQL 的函数、查询、参数和依赖摘要不变，仅因文件内容/行号变化刷新审查记录。检查健康查询调用方 API/导演/Media/Indexer/网关的同步启动和故障传播；不把服务停止期间的旧监控快照当作当前正常结果。合并回归同时刷新旧单测中的同步节点 ID、清理 rowcount 和健康 RPC 夹具；生产协议不为旧 mock 增加兼容分支。

先完成新 Case、真实隔离 collection、SQL/同步/Indexer 回归，再提交推送、核对另一窗口最新提交和迁移结果后发布。部署前保留配置、代码、所有原任务/云沙箱身份；依赖就绪后恢复同类全部实例，检查实际配置、入口静态文件、原任务恢复与索引水位。回退只恢复上一已合并版本代码，保留 SQL 窗口已迁移结构和全部数据，不恢复旧库覆盖新数据。
