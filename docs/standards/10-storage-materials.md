# 10. 存储、素材与本地缓存

## 后期音频可用性

- 新后期确认在事务外执行只读预检，沿用 CLI 总超时与导演准入预算；只传计划直接引用且存在于权威 workspace 的音频文件名，不传全工作区清单、不下载媒体。workspace 文件不能以导演本地缓存是否存在判定；素材沿任务绑定的精确视图和已授予包路径验证，不能扩大为整个缓存目录可读。
- 镜头、音轨、音效清单各至多 4096 项，音频路径至多 4096 UTF-8 字节；这是输入协议边界。索引最多 4097 项，读取字节上限由数量和路径转义预算推导。超界明确拒绝，不截断成看似完整的结果。只计启用且对应活动镜头的音效，目录不当作媒体文件。
- 预检只针对当前方案；改变预设或音频方案必须重新确认。预检后发布确认须校验原 turn、lease 和 workspace 指纹；失败、取消、超时或过时计划不得发布新确认。正式合片重新解析实际输入，报告真实缺项，不直接沿用先前文件存在结论。旧任务、旧确认与原产物不回填、不重放。

## 存储边界

- MySQL 保存元信息、版本、引用、发布变更、对象引用和校验摘要。
- BOSS 保存不可变 ZIP、预览、原始大图/音频/视频和任务产物。
- Milvus 保存可重建的当前可发现搜索文档。
- 每个业务进程使用独立包目录和 `cache-state.sqlite`；同机多进程也不共享一份逻辑缓存，跨机器更不得挂载同一缓存、SQLite、配置、临时目录、锁或日志文件。
- 所有数据、临时文件、解压目录、日志和缓存必须位于节点本地数据盘；`require_data_disk/require_data_path` 同时拒绝系统盘和已知网络／集群文件系统，启动失败即退出。
- 同类型服务“配置相同”指每个节点部署内容相同的本地副本，不是共享配置文件。跨节点状态只经 MySQL、BOSS/S3、Milvus、Redis 和稳定业务 ID 传递。
- API、DSH、生成和剪辑 Worker 在线启动必须配置 `XIAOBAI_S3_BUCKET`；本机 `objects/` 回退只允许隔离单测，不得成为跨 Worker 恢复协议。

## 素材版本语义

- `material_items` 是当前投影，`material_item_versions` 是不可变版本，`material_release_changes` 是增量水位。
- 对话首次选中 X 后持久化 `(item_id, X)`；发布 Y 后旧对话继续 X，新检索发现 Y。
- 任务引用必须保存精确 item/version，不能只保存“当前 revision”再临时解析。
- 每个运行视图必须自动固定 `platform`、`shared_assets`，并从不可变 descriptor 有界固定蓝图角色与小队成员的传递依赖；详情可见但执行视图缺包属于协议错误。
- 集中素材模式只允许当前 conversation/task exact view。Loader、Landlock、脚本输入和远程编辑不得回退仓库旧 `templates/` 或实验 `library/`；同步关闭的本地开发模式除外。
- workspace／方案／工具结果中的素材地址必须是稳定逻辑地址，禁止持久化 PID、临时 view 或物理 package-cache 路径。restore 按当前绑定的 item/version/SHA 解析，不借用旧进程缓存、不自动换版本。
- 合法素材链接 resolve 后可位于 view 外；只允许该视图明确绑定的包内文件，不能靠放开整个缓存根解决。预览／下载同时匹配目录类型与 slug，同逻辑路径的不同素材必须报冲突。
- 用户上传附件使用对话 `asset_id` 授权；角色槽位需要上传图时，服务端在同一次 Plan 调用中校验 `asset_ids` 并转换临时 upload ID，不能要求用户或模型拼内部路径／ID。
- 附件直传引用使用 `object_id/etag/size` 固定对象，不要求已有 `sha256`。沙箱准备必须先通过原 ETag/大小约束读取，再按原始字节分块计算缺少的 SHA-256，写入执行输入清单；不得把 ETag 当成 SHA-256、改写原存储引用或按图片格式特判。文本、图片、二进制、压缩包、无扩展名和空文件遵循同一规则。已有内容寻址引用继续校验原摘要；同一冻结引用在修订中复用摘要，输入清单落盘前中断可重新读取校验，运行时继续独立校验大小和摘要。
- 自定义剪辑的 `input_files/require_input` 必须同时存在于本地 helper 与 `shared.edit_runtime.bundle()` 实际上传的云端 helper；回归必须执行真实 bundle，不能只测实验目录副本。输入只从宿主有界授权清单选择，兼容 inputs/workspace_inputs/uploads、角色与文件名后缀；缺失或多个匹配明确失败，不扫描目录猜文件。选择不解析类型，二进制、无扩展名和空文件均保留原字节。
- 自定义处理只通过 `run_sandbox_task` 声明 input_mode=selected/none 与 input_refs；任何附件类型及零字节文件保留真实身份，不按扩展名猜输入。edit_context 仅描述可选素材，不传输文件，也不在宿主执行自定义脚本。沙箱 Agent 读取冻结 inputs[].local_path，用 artifact_path 交付。旧直接脚本任务只保留历史、诊断和清理身份，不能新建或自动重放。
- 媒体任务交接给 turn 时，事务内先建立新 active 引用，再释放父引用。
- 普通软删除阻止新发现但不破坏历史绑定；版权/安全/隐私撤销通过 `material_revocations` 覆盖历史。

## 上传与变更

- 上传先创建 attempt 记录，再做格式、路径、清单、大小、hash、引用和预览校验。
- 成功发布在同一事务写版本、文件明细、搜索文档、release change/state 和上传历史。
- 失败保留用户可见记录、详细原因和示例包入口；记录列表分页。
- 修改/替换和软删除只能由原上传者执行；默认管理员权限不绕过归属。
- 原始包和版本历史不硬删除；需要物理清理必须经过引用/保留策略和审计。

## 搜索与 Indexer

- MySQL 是索引源，Milvus BM25 是唯一在线全文召回；不得回退到本地 FTS、全表 LIKE 或每 Worker 整库索引。
- 两个配置相同的 Indexer 竞争 MySQL leader 租约；不配置实例编号。
- 首次无可用索引时阻断 readiness，不能以空搜索结果假装成功启动。
- 基准使用一致 SQL 快照、独立候选 collection、数量/hash/样本校验后原子切 alias。
- 发布后的物理 collection 应视为不可变；新变更构建新候选，避免旧 leader 的迟到写污染当前索引。
- 最终实现禁止对当前发布 collection 原地增量更新；候选发布固定的一致快照，后续 revision 下一轮单独构建，不在原候选上无限追赶。SQL 指针是权威，alias 不是业务路由依据。
- 远端 Milvus 调用期间不持有 MySQL 事务；租约丢失后旧进程不能发布 alias。
- 新版本检查、周期基准重建、批次和旧 collection 保留均由配置控制；已经删除的原地增量追赶阈值不得重新引入。

## 按需包缓存

- 只有任务真正引用精确版本时才下载原始包；十万素材元信息可搜索不等于每进程下载十万包。
- 下载到唯一 staging，校验 BOSS size/SHA、ZIP 路径、文件数、展开总字节和清单后原子 rename。
- 已有 ready cache hit 必须重新比对 SQL SHA 和 canonical path；不为命中内容再次预留空间。
- `material_process_cache_status` 仅用于观测；上报失败不得阻断已校验包的读取、使 ready 变为 error 或覆盖原始下载／校验异常。一次上报失败只记录原因，不在业务路径追加重试。SQL 精确版本与撤销校验、SQLite 包状态、完整性、磁盘预算及 GC 租约仍是必守边界。
- 下载失败不能覆盖已可用版本，临时目录不能成为 current。
- 跨进程磁盘预算使用文件锁预留在途字节；检查型“当前大小 + 新包”不足以防并发超额。
- SQLite 记录 downloading/ready/error、last access 和字节；启动把中断下载标错并 quick_check。
- `lease_package` 自身必须幂等初始化本进程缓存，不能依赖同步线程先运行；初始化仍受本进程锁保护。

## 引用和 GC

物理删除本地包必须同时满足：

1. SQL 没有 active task ref；usage 计数只作快速判断，精确引用表是审计真相。
2. 本地 `.lease` 可取得排他锁，且锁文件身份没有被重建替换。
3. 目标超出 TTL 或容量高水位；按 last access 有界清理到低水位。
4. 不在下载 staging、原子切换或正在读取中。
5. 删除前在目标版本锁下再次核对引用，避免检查后新增引用竞态。

清掉本机副本不会删除 MySQL 元信息或 BOSS 原件，后续可按精确版本恢复。

## 素材馆状态

- 列表只展示摘要和中央 readiness；点开具体素材再分页展示文件、历史、引用、Indexer 和进程缓存状态。
- 不建立“素材数 × 服务进程数”的全矩阵；只有实际缓存某版本的进程稀疏上报。
- 同步节点总数和当前页节点分开，不能用分页条数冒充部署数。
- 状态离线判断使用 heartbeat/stale 配置，不因旧进程记录永久显示在线。

实现和容量证据见 [素材 V2](../../deploy/MATERIAL_LIBRARY_V2.md)、[运行链路审计](../../deploy/MATERIAL_LIBRARY_RUNTIME_AUDIT.md) 与 [搜索基准](../../deploy/MATERIAL_SEARCH_BENCHMARK.md)。
