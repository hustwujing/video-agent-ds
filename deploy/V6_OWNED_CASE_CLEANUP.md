# V6 真机夹具的准确会话清理

2026-12-16。本次仅修改验收入口与测试，不修改共享删除状态机，不执行线上 SQL、云模型、供应商生成、停服或部署。

## 原缺陷与最终边界

`run_real_user_chaos_matrix.Client.cleanup`、`run_real_material_shoot.cleanup`、`run_real_live_browser` 原先直接调用没有会话范围参数的 `conversation_deletion.process_one()`。该函数首先领取全局 finalizing 任务，再领取 queued/running 任务；测试入口可能推进与自己无关的删除。原 browser 收尾还会枚举账号所有会话并清除其租约。

这些入口现在完全不调用全局消费者。普通 Client 只向原 cid 提交一次现有 DELETE；明确 409/503、连接断开或其他不确定结果不重试、不取消任务、不注销或归档账号。DELETE 的 404 仅允许继续查询同一原删除任务，不等于清理完成。人工素材夹具保留原 lease、终态任务、provider、sandbox 与 callback 围栏，仅取消已证明属于该人工夹具的 queued media callback，然后通过原 `enqueue` 提交准确 cid。新增原 discovery model 的 started/unknown 检查包括已归档请求，不改回执、付费身份或模型占位。

所有入口只按 `conversation_deletion_jobs.conversation_id` 唯一键等待实际后台服务完成。默认每 2 秒一次，最多 151 次／300 秒；这是**串行真机测试收尾的有界轮询例外**，不是新增用户运行路径。每次查询独立短事务，睡眠在事务外。实际消费者仍为已有 Indexer 后台清理。后台停用或持续未决时保留原数据并明确失败，不由验收脚本接管全局队列。

账号归档需同时确认原 parent owner、`is_deleted=1`、`deletion_state=deleted`、无原 lease/director turn、原 deletion job=done，且 owner 索引最多读取 2 行确认账号仅有这一会话。账户原 id/username 必须准确匹配。并发重复收尾只产生一次账户状态变化；已经归档的准确对象可重入。不会清理第二个会话来满足检查。

## Session、失败与调用者

当前 HTTP 鉴权读取 login session，并不因账户 `is_deleted` 自动拒绝 session，因此不能先软删除账户就宣称登录已撤销。

普通 Client 在原删除后台完成后调用现有 POST `/api/logout`，成功才归档账户。Chromium 子进程完成原 DELETE 后调用同一 logout；只有实际 200 才在最终结果带 `session_revoked=true`。父进程核对三个子事件中相同 username，以及 setup/result 相同准确 cid，然后只观察该任务完成。子进程超时可解析已返回事件，但缺 cid、缺最终 logout 确认或身份不一致时不猜测、不枚举账号会话，保留账户。日志不包含 cookie、token 或它们的 hash。人工素材夹具从未创建 HTTP session。

Client 的业务结果延迟至收尾后输出，包含准确 `cleanup_complete`。清理未完成而原业务没有异常时抛出 `CleanupIncomplete`；已有原异常时输出独立清理结果并保留原异常。素材入口与上传重拍入口最终报告把清理失败记录为 failed。上传重拍还保留原业务异常优先，不因收尾异常或报告写失败改写原失败。

已核对 `run_real_paid_matrix`、`run_real_v3_template_shoots`、`run_real_v3_director_extensions`、`run_real_generation_domains`、`run_real_v3_stage_matrix`、`run_real_upload_reshoot` 的调用。strict cleanup 的异常会阻断忽略返回值的调用者成功退出；提前输出的业务结果不能替代最终进程门禁。stage matrix 的最终状态由主线程同步收紧。`run_real_upload_edit.py` 未修改。

## SQL 与锁序

新增 helper 和 browser 精确读取共 9 个 SQL 调用点，复用未决模型检查 1 个调用点。私有 `.data/source-migration/v6-owned-cleanup/sql-plans.json` 保存原 SQL、query/function/file SHA、真实 EXPLAIN JSON 和 SELECT 的 EXPLAIN ANALYZE。

隔离库在 accounts、conversations、conversation_deletion_jobs 各准备 1 万条背景；conversations 为同一 owner 历史。实际结果：

| 路径 | 索引／边界 | 实测 |
|---|---|---|
| parent、account id/name、deletion cid | 原唯一键，最多 1 行 | 各 SELECT 实际 1 行 |
| owner 会话哨兵 | `ix_owner_created`，原索引顺序 LIMIT 2 | 同 owner 10001 行中实际读取 2 行，无 filesort |
| account UPDATE | 原 id/username，最多 1 行 | EXPLAIN 后真实 affected=1，事务回滚 |
| 未决模型复用 | `idx_discovery_conversation`，started/unknown 各 LIMIT 1，合并后 LIMIT 1 | 实际验证两个索引探测；该计划夹具模型表为空，不冒充 1 万模型压力测试 |

归档锁序为原 conversation 锁→只读原 deletion job/owner 哨兵→准确 account 锁与更新，不锁全局删除队列，不使用 session owner 全表更新。人工夹具仍从原 conversation 锁开始；新增 discovery 查询只读，不引入模型请求锁或反向锁序。原 enqueue、callback 取消、素材引用释放继续使用既有事务。共享 SQL/schema 未改变。

## 验证与证据范围

`tests/check_owned_case_cleanup.py::OwnedCaseCleanup` 的 9 个 selector 使用随机自有 MySQL 数据库、回环 HTTP 和必要的自有 Redis。回环 DELETE 执行现有 `api.studio.delete_conversation`，logout 执行现有鉴权与 `api.main.logout`；不宣称覆盖完整已部署 API 中间件或真实云 Agent。HTTP reset/503 为明确控制的服务夹具，409 为现有产品事务真实拒绝。没有宽泛预期错误豁免，`POLICY.expected_errors=[]`。

9 项覆盖准确 cid／外会话不变、后台完成及并发重入、running/accepted/unknown 拒绝、连接断开与 503 无重试、缺 logout 证明、错 owner／额外会话／等待期限、已归档模型 unknown 的原 lease/全回执保留，以及原 logout 后原 session 401。所有真实操作经 DirectToolEvidence 采集，外层统一 runner 独立读取原字节与 SHA；9 项过程 passed，观察到错误 0。它们是直接工具与真实依赖测试，不是自主 Agent 真机。

原 `FixtureCleanup` 4 个 selector 保留业务断言，明确由测试的自有数据库模拟后台 worker；新增 started/unknown 原模型请求负向覆盖。另有 3 条纯合同测试覆盖原异常优先、浏览器缺 cid 禁止 SQL 猜测、重拍报告收尾，不计作真实依赖过程门禁。

私有证据根 `.data/source-migration/v6-owned-cleanup/`：`first.log`、`second.log`、`final-business.log`、`final-contracts.log` 保留各轮结果；`process-release/` 为最终源码绑定的 9 selector 私有 manifest、独立 runner 报告与汇总（原 `process/` 8 项和 `process-final/` 9 项均保留）；`sql-plans.json` 为 10 调用点真实计划。原业务失败报告未改写。

复现时先加载私有 mysql.env，但每个测试类必须自行创建并销毁随机隔离库；127.0.0.1:13307 是本机正式 MySQL 实例端口，不能据端口声称隔离。不可绕过随机库 fixture 直接运行其写语句。

```bash
PYTHONPATH=.:tests:dsh-worker:edit-worker .venv/bin/python -m unittest \
  check_owned_case_cleanup check_fixture_cleanup -v
```

独立过程入口是 `tests/check_owned_case_cleanup.py OwnedCaseCleanup.<selector>`，使用该模块 `POLICY` 和私有 manifest。TMPDIR、DATA 必须位于数据盘；不传生产云入口或执行任何真实付费 case。本轮无需重跑十万入口压测：未改变产品 SQL、队列、共享状态机或服务配置，仅移除了验收脚本可能领取外会话任务的行为。
