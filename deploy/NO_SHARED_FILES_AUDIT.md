# 多机部署无共享文件专项审计

## 结论

小白的跨机器协议不依赖共享配置文件、共享工作目录、共享 SQLite、共享素材缓存、共享锁或共享前端目录。同类型服务在每台节点部署内容相同的本地配置副本；MySQL、BOSS/S3、Milvus、Redis 是唯一允许的共享集群依赖。

`XIAOBAI_DATA` 启动检查现在同时拒绝系统分区和 NFS、CIFS、SMB、CephFS、GlusterFS、Lustre、9p、virtiofs、sshfs 等共享文件系统。API、DSH、生成和剪辑 Worker 缺少 `XIAOBAI_S3_BUCKET` 时拒绝启动，避免把本机 `objects/` 误当成跨 Worker 对象存储。

## 文件与权威矩阵

| 内容 | 所在位置 | 生命周期 | 跨机器恢复方式 |
| --- | --- | --- | --- |
| `runtime.env`、服务 env、Milvus token | 每节点本地，0600 | 随节点部署 | 配置系统复制同值；运行时不读其他节点文件 |
| DSH Harness home、socket、turn workspace | Worker 本地临时目录 | turn／进程级 | session checkpoint 和 workspace manifest 写对象存储，MySQL 保存引用 |
| `cache-state.sqlite`、素材包、task view | 每进程 `process-PID-nonce` | 可丢弃缓存 | 按 MySQL 精确 item/version 从 BOSS 重建 |
| Indexer 基准 SQLite | leader 本地临时文件 | 单次基准，成功/失败均删除 | MySQL 搜索投影重新生成；不参与在线查询 |
| 文件锁、space reservation、maintenance lock | 单节点本地 | 进程／操作级 | 只协调同节点；跨节点另由 MySQL 租约、计数和维护屏障裁决 |
| API/Worker 日志、诊断、PID | 每节点本地 | 有界轮转 | 不参与业务恢复 |
| 不可变前端目录 | 每个入口节点本地 | 版本化保留 | 各入口发布相同 hash 后独立切换，不挂 NFS |
| 用户附件、素材包、checkpoint、workspace、产物 | BOSS/S3 | 持久不可变对象 | 任意 Worker 按对象引用、size、SHA-256 下载 |
| 任务、租约、引用、revision、对象引用 | MySQL | 持久权威 | 任意实例按业务 ID、token、版本接管 |

## 代码路径复核

- `shared/library_paths.cache_root()` 含 PID 和随机进程 nonce；SQLite 和 package cache 均位于该进程根。
- workspace JSON 在 `ObjectStore.snapshot(portable=True)` 时把工作区和素材物理地址改写为稳定 token；恢复时只解析当前任务已绑定的精确素材版本。
- 沙箱 inputs 持久化 `asset:`、`workspace:`、`material:` 引用与对象引用；`local_path` 只在目标执行环境暂存后生成。
- DSH 会话结束先关闭单会话，再把 checkpoint 归档到对象存储；新 Worker 不读取旧 Worker 的 Harness home。
- Indexer 的候选 collection 名、leader token 和进程 node 均为随机运行身份，不是配置实例号；临时 SQLite 在 `Projection.close()` 删除。
- 本地文件锁从不作为跨节点权威：素材 active ref、队列额度、租约 fencing、维护屏障和索引发布水位都在 MySQL。

## 部署要求

每台节点独立创建 `XIAOBAI_DATA`、环境文件、缓存和日志目录。配置分发需核对内容 hash，但不得使用共享挂载。所有节点必须指向同一业务 MySQL、同一 Redis namespace、同一 Milvus database/alias 和同一对象桶。多入口节点分别运行不可变前端发布、hash 核对、`nginx -t` 和 reload。

验证覆盖：跨 Worker 删除旧缓存后从 HTTP 对象存储恢复、旧进程物理路径重绑定、checkpoint 在新 Worker 恢复、同素材同版本的进程级缓存隔离、SQLite 损坏重建、Landlock 不越出精确 view、Redis 丢通知后的 MySQL 兜底，以及真实 TCP/进程故障接力。
