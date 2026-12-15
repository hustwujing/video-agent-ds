# V6 用户入口原请求日志与取消保护

本次仅修改验收测试入口，不修改 API、Worker、业务 schema、预算配置或供应商协议。真实运行仍需显式授权；本次只做本机普通验证及准确历史自有夹具的 EXPLAIN，没有新模型、沙箱、生成、生产 DML 或隔离库建删。

## Case 与兼容边界

共同 `tests/run_real_user_chaos_matrix.py.Client` 保留 12 个 selector：`user_simple_help`、`user_conflicting_requirements`、`user_ambiguous_flip_flop`、`user_duplicate_click`、`user_reused_request_id_conflict`、`user_rapid_burst_capacity`、`user_missing_attachment`、`user_corrupt_video`、`user_wrong_type_attachment`、`user_cancel_and_resume`、`user_complex_plan_only`、`user_restart_and_resume`。`tests/run_real_v3_director_extensions.py` 的 `director_native_tool_first` 同样复用。原业务断言和明确重复请求测试保留，未把受理、最终文案或 suite exit 0 当作真实工具路径证明。

`Client()`、`start/call/message/upload/events/cleanup` 的参数接口不变。图片／视频上传编辑入口仍调用同一 Client，获得相同安全日志；没有重跑任何既有图片或 45 秒任务。素材导出 `ExportClient.call` 明确复用导出专属原请求日志及期限，构造 Client 不额外创建日志；不把专属 override 解释为无日志兜底。V4 入口由独立专项接线，不因仅持有 CookieJar 就声称已经拥有共同 Client 的提交保护。

## 提交、期限与费用

首次有副作用调用前，独占创建 DATA/real-machine-results/user-intents-* 目录（0700）及 journal.json（0600）。记录账号用户名／密码、准确 owner/cid、每条原请求的 method/path/body/request_id/SHA、尝试次数及原回执 turn_id；凭据只在私有文件，stdout 仅报告日志路径。文件与父目录均 fsync；新旧日志不覆盖，变更使用独占临时文件和原子替换。每次最多 128 条写操作、请求 256 KiB、日志 1 MiB。磁盘失败在提交前停止；提交后的日志失败保留原意图并阻断后续写操作。

500、畸形成功回执、重定向、传输异常或超时都视为原请求未确认，不能换 request_id 重发、自动清理或启动下一阶段。仅实际 HTTP 503 且 waiting=true 的明确准入拒绝可在原参数下最多 6 次等待，每次最多 30 秒且不得超过本次剩余期限。测试中的重复点击和请求号冲突是原 Case 明确断言的操作，仍使用相同原 request_id，不增加未知重试路径。重定向不会转发会话凭据。

成功 JSON 在解除原意图阻断前核验接口必需身份：新会话的 id、消息／交互回复的 turn_id、上传与完成的 id 均须为真实 32 位十六进制标识；上传意图还须有界且安全的 URL／headers。实际 HTTP 200/201/202 返回空对象或缺字段仍为 unknown。注销等无身份成功回执不被错误拒绝。该保护仅检查响应协议，不从文案推断任务已完成。

API 每次连接／响应总期限最多 60 秒，响应最多 2 MiB；慢响应头或持续滴流均受真实 Linux 进程 alarm 限制。上传最多 64 MiB，PUT 总期限最多 120 秒、回执最多 16 KiB，原 upload ID／字节数／SHA 在发送前保存，不将签名 URL 输出或存入日志正文。外层已有更早 alarm 时不得延长；只允许主线程顺序执行，不创建超时后继续发送的后台线程。

共同 Client 整次期限默认 1800 秒；chaos CLI `--timeout` 为 60–1800 秒、默认 1200 秒，覆盖所选集合。原 `XIAOBAI_REAL_USER_TIMEOUT` 是每次 idle 等待，限制为 1–1800 秒并受整次剩余时间约束。native 单例也受 1800 秒整次 alarm。超时不代表远端取消，原任务留待准确查询。清理另外最多 300 秒，仍服从外层更早期限。

这些 Case 不批准图片／视频生成。真实导演、检索、视频理解、沙箱可能收费，日志记录验收进程实际配置的 DSH 请求数／总期限、发现期限、参考理解调用数及期限、审片期限、沙箱请求／时间预算；必须与发布前服务配置一致性检查结合。该快照不是美元上限，也不是生成 quote，不改服务阈值。两个语义不得混淆。

`user_restart_and_resume` 须 `--allow-service-restart` 且由根代理独占窗口执行；默认全集仍包含它，没有标志时在创建账号前拒绝，不静默漏跑。重启前原服务操作意图持久，任何不确定重启结果不自动重启第二次。

## 列表、清理与取消

历史最多 100 页、4096 原事件、累计 8 MiB；有后页但没有前进游标时拒绝，不能截断后当作完整证据。`database_rows` 最多返回 64 turns 和 32 media jobs，额外一行为溢出哨兵。媒体按已有索引顺序有界读取后在内存按原 pk_id 排序，保留原时间顺序断言；每个 result 限 256 KiB。没有逐任务 N+1 或新增 JOIN。

所有 cleanup 继续调用原 owned owner/cid 校验、精确删除完成等待、原 session 注销和账号归档。unknown journal 不发 DELETE；没有准确 cid 时不枚举账号会话。原异常优先；cleanup、日志或归档失败不能先输出成功。native 的成功 receipt 已移到 cleanup 成功后。失败时保留私有原身份，不能用新账号或新目录重跑来代替对账。

三个既有 seed handoff 的父 CAS 增加 `director_cancel_requested IS NULL`，原 turn CAS 增加 `cancel_requested IS NULL` 并使用 `uk_turn_id`。真实 schema 的这两个取消字段是 nullable DATETIME；running 取消只写时间戳时也必须拒绝迟到完成。父→turn→素材 release 同事务，任一 CAS 失败回滚，不释放引用，不恢复旧 lease。

## 验证与 SQL 证据

普通离线验证使用真实 loopback HTTP、私有文件和 SQLite 内存谓词；覆盖 unknown、原请求只发送一次、慢滴流、字节超限、fsync 前后失败、明确准入同参数等待、准确上传意图、取消／迟到回滚和无成功 receipt。SQLite 验证直接读取真实 nullable DDL、执行源码谓词，但不能证明 MySQL 锁或实际运行数据行为。相邻 uploader、runner、owned cleanup 与 seed handoff 普通回归分别记录；缺过程 hook 仍为 needs_review，不伪造真机通过。

最终组合普通回归 52/52 通过（新增 Client 合同 19 项及相邻 33 项），原始输出保存在私有 `offline-client-delivery.log`；编译、规范链接检查与 diff 检查通过。中间回归发现相邻 V4 下载测试仍使用旧输出目录／外源请求约定，由 V4 专项将夹具接到私有 DATA 路径、将外源无 Cookie 改为发送前拒绝，二进制与认证断言保留；中间失败日志保留。

私有 `v6-director-entry-review-1bbd3d18b2/client-queries-v1.json` 包含 6 条准确 SQL／参数及函数 SHA。实际 `client-actual-explain-v1.json` 使用已完成 Codex 自有历史 cid/owner/turn：turn 列表 ref `ix_turn_conversation` 估 3；media 列表 ref `ix_media_conversation` 估 1；父 const `uk_conversation_id` 估 1；两个 handoff UPDATE 分别 range `uk_conversation_id`／`uk_turn_id` 估 1。账号已归档，账号 SELECT 为 no matching const；原父 lease 已是 NULL，这些计划不证明正常 active 行的行为。无 ALL/index/index_merge，也未执行 DML。EXPLAIN UPDATE 使用普通事务后 rollback，不伪称 READ ONLY 事务允许 UPDATE EXPLAIN。

最终 `client-queries-final.json` 逐条校验上述 6 条 SQL、参数 AST 和所在函数 SHA 均未变；HTTP 回执与历史游标保护造成的文件 SHA 变化单独绑定，不替换原 EXPLAIN 证据。

原 resources 投影缺 turn_id／username，两次预检错误单独保留：第一次未连接，第二次只有 START/rollback，均无 DML。准确 turn 从原 sql-receipts 与 resources 交叉绑定，username 只按 resources 原 account.id 做一次 `uk_account_id LIMIT 1` 读取，未猜身份或访问新的在途任务。该辅助只读查询只在私有审查脚本，不增加任何运行查询。

旧 reshoot 普通 cleanup 测试仍使用无预算的旧入口，首次邻接回归实际失败已保留；仅将该测试接到已批准 PaidInvocation、显式 max-credits，并从原 fixture 记录核对未清理。原异常优先和未清理断言保留，不修改真实夹具来迎合测试。本次没有十万用户容量实测，不将这些低并发验收约束当作容量认证。

实际 `user_simple_help` 首次执行暴露空媒体结果的驱动类型差异：PyMySQL `DictCursor.fetchall()` 在零行时返回空 tuple，原代码直接 `.sort()` 引发 AttributeError。现将已受 LIMIT 33 限制的结果转换为 list 再排序；SQL、往返数、排序语义与事务均不变。普通回归使用实际 DictCursor 的空结果重现，防止仅用 list 替身遗漏；原线上失败、原账号会话清理证据保留，不能把修复后只读复核记作重新执行整个用户 case。
