# V6 隔离入口的准确资源归属

本次只调整测试设施，不修改产品、公开 Case 身份、业务断言或统一过程门槛。冻结的 r4/r5/r6 及原失败报告保持原样；本修复需要新的提交／执行器绑定，不得热改正在运行的批次。

## 浏览器确认卡（原 unit 94，1 Case）

`tests/check_media_scope_client.cjs` 不再使用默认 3460 或外部传入的 `TEST_BASE`。原入口持有一个绑定 `127.0.0.1:0` 的静态服务，只读取工作树 `frontend` 内真实文件，拒绝路径逃逸和超过 4 MiB 文件。最多 16 条连接，读取／请求 5 秒；关闭时只操作该 server 的连接，最多等待 5 秒。浏览器创建失败也关闭服务。页面阻止 service worker、外域请求；API 由原 Playwright fixture 准确响应，无 SQL、付费或生产调用。

保留图片／视频／后期卡片、HTML 转义、准确作用域、并发点击去重和过期确认错误提示的原断言。只有原断言全部执行且 browser/server/socket 实际关闭后，才输出原 selector `image_video_post_exact_scope_double_submit_and_stale_confirmation` 的业务 JSON。原 `RM-NEXT-BROWSER-001` 没有补造过程 claim；当前真实 Chromium 定向结果为业务通过、0 错误、过程 `needs_review`（旧采集范围／工具路径证据不足）。这只解除资源安全 hold，不代表过程通过。

## 专用测试 Milvus（原 unit 8，58 Case 中的一个实际外部资源 Case）

`tests/v6_milvus_hooks.py` 为原 `test_two_indexers_and_real_milvus_candidate_publish` 保存准确原 collection/alias；只接受固定专用测试端点 `http://127.0.0.1:19530`、database `default` 及本次生成的完整 UUID 名称。没有列表扫描、前缀删除或全局清理。

`tests/owned_milvus_resources.py` 在创建前以 `O_EXCL` 写入私有 `XIAOBAI_DATA/milvus-owned/<uuid>.jsonl` 并 fsync。每个记录包含原名称、端点、database、PID、时间、序号和实际阶段；最多 32 条／64 KiB。准确只读预检查证明 collection 和 alias 原本不存在后，才持久化 `create_intent` 并准许创建。切换 alias 前另记原 `alias_intent`。名称已存在或读取未知时，不删除／覆盖已有对象。

无论原方法正常还是异常，hook 都按原身份尝试清理并独立查询实际不存在。删除 alias 前必须确认其仍指向原 collection；指向其他 collection 不删除。创建返回未知仍持有原 intent，只处理原资源，不重试创建。清理／核查异常保留异常类和原异常；多个错误使用异常组共同上抛，不再吞掉原 `finally` 中的错误。客户端或进程消失不能被解释成资源已删除。Indexer.close 会清除缓存客户端，因此清理单独建立显式 `MilvusClient(uri="http://127.0.0.1:19530", db_name="default", timeout=5)`，不读取已恢复的环境或 token；原 drop_collection 也临时准确指向此实例。该清理实例在最外层 finally 显式关闭。离线 foreign ENV＋实际 reset_client 路径验证了这条边界。

正常路径产生三次已声明、准确绑定原 alias 的 SDK `1600`：创建前不存在检查、产品原 switch 查询、清理后的不存在检查。原业务的 SQL 双 Indexer 租约竞争、原文档插入／读取、工具次数与原身份断言保持。`EXPECTED_ERRORS` 只将这个 selector 的精确次数从 2 改为 3，其他 SDK 拒绝／超时／外部身份不是预期。原两次政策下旧报告不改写。

外层隔离执行器必须在 DB／子进程检查之外调用 `owned_milvus_resources.audit_journals(unit_DATA/'milvus-owned')`。它只读准确单文件，核对身份、序号、上限、固定端点和实际终止记录；清理错误、缺最后核查、额外文件、截断、符号链接或未知结果硬停。即使随后资源不存在，已有清理错误也不能被该 parser 抹掉。未授权预检查失败的日志只能证明没有本次变更授权，不能证明其他人的资源不存在。人工恢复先复核原日志／实例身份，不猜前缀删除。

## 验证与边界

- 普通离线组件 `tests/test_owned_milvus_resources.py` 的 12 项检查通过：正常原身份、创建响应未知、已有 collection/alias 拒绝、alias 改绑、清理超时、序号／截断、记录上限、symlink、非布尔存在结果和原错误／日志 I/O 错误共同保留，以及真实 hook finally 在原方法失败和 client 重连失败时仍关闭 journal／reset 并保留原异常（离线替身组件验证）。它们不是真实 Milvus Case，不新增真机 manifest 身份。
- 浏览器原 1 selector 已执行真实 Chromium／自有静态 HTTP，业务通过；过程仍待核查。
- 真实 SQL＋专用 Milvus 单 selector 已在串行窗口执行：`RM-MATERIAL-006` 业务／过程通过，准确 3 条预期 1600、26 条工具事件。原测试库删除，全部隔离 schema 集合前后相同；实际 subreaper 无残留。原 collection／alias 的准确查询和 8 条原 journal 证明不存在。其余 unit8 的 57 个 case 未在此次定向重复执行，后续全量按各自原结果验收。
- 产品 SQL 文本、锁、路由、容量、配置无改动；已有 hook 的单行 SQL 租约复核保留。数据库产品性能及十万用户负载不适用本测试设施修复，不据此新增容量结论。

## 本次私有证据索引

工作树 `.data/source-migration/v6-milvus-hold-validation-b2c6eb2d720045249e2ee1bfdba8a724/` 保存单 selector 原报告、完整原 raw、准确名称、资源 before/after 和 journal。`process.json` SHA256 为 `9413fea4a0c97900ed0f76a80a54f01bb5917a94e4c5e15d8a363e39be1e5513`；原 raw 为 25469 字节，SHA256 `3cdc83ea7e8213b820a8ce4cbfb1a6542ec5b669d05c869ae155c45e01331234`。原 journal 为 2306 字节，SHA256 `5515390cdd2050971160280e0638086de068bf9e34b6fcff6166305fb9d21658`。名称只保留私有证据，不发布用户或其他资源清单。

浏览器原报告在 `.data/source-migration/v6-hold94-3628bf30edae4c41a9b258ac78bea444/process.json`，原 verdict 为 `needs_review`，没有改写为 passed。文件、日志和数据均不提交。

最终客户端身份修复后另建独立单 selector 复验，原报告保留：目录 `.data/source-migration/v6-milvus-hold-final-f711ae1d4069429f950d0b1e5796fa9e/`；`process.json` SHA256 `110e183f851cfe206a869f993fd1793fa183a676f53b1179005b848229262af3`，原 raw SHA256 `2e943346ac8e8135a628f4d55dcff8e2d1518d09669851ec354ce6a5baba513a`，原 journal SHA256 `35babe32150e880b48e19adfe4a27a17558e25511af11f8933b8d9b83b138482`。业务／过程均通过、准确 3 次预期错误／26 个工具事件；当前隔离 schema 集合另经只读重采样，与 r6 首个 unit 运行前完全一致。旧 r6 因另一个测试窗口建库而硬停的结果原样保留，恢复资源审查不是改写旧门禁。
