# 沙箱原身份清理与本地未知释放

故障证据：原清理先查询库存，查询或配置持续失败即无法到达期限判断；原创建 INSERT IGNORE 等价分支在已有 active 身份时仍可再次调用 create。修复保持统一 Media Worker 和 SQL 权威，不新增服务。

## 协议

- 创建使用独立短命子进程，但不新增服务或调度器。总墙钟取 `SANDBOX_PROVIDER_REQUEST_TIMEOUT_SECONDS`（默认 60 秒）与原 preparation deadline 剩余时间较小者；进程组超时 TERM 后最多 1 秒 KILL。Linux 父进程死亡信号覆盖 Worker SIGKILL，SDK 慢响应/解析不能继续占住宿主线程。子进程地址空间 256 MiB、匿名输入 16 KiB、输出 64 KiB；原凭证和 envd token 不进入命令行或日志。成功客户端直接本地恢复，不额外 connect/resume/续期。
- 创建超时/进程退出/回执解析失败保持原 SQL allocation 身份和 unknown；已有原 metadata 查询和释放期限负责后续处理。新封装不增加 SQL 或 Redis 操作，原 create 前后的 media→allocation 锁顺序、单行唯一键、迟到 fencing 均不变。并发仍由编辑执行池与原全局沙箱配额限制；每个已准入创建最多一个子进程，两个 Media 实例配置相同。

- 首次插入原 job/attempt/token 的调用才可创建。重复调用返回核对中；失去回执不重发。准备自动恢复只在原分配已确认清理、无 execution 且原有限次数允许时进行。仅 expired_unknown 不允许准备重试。
- 原分配创建前保存 unconfirmed_until = 当前时间 + max(SANDBOX_UNKNOWN_RELEASE_SECONDS, 请求 TTL + SANDBOX_PROVIDER_REQUEST_TIMEOUT_SECONDS)，默认未知期限 3600 秒。历史记录从原 ctime/预期 expires_at 计算，迁移不移动旧时间或修改原身份。
- 清理按原 job/attempt 唯一键领取 cleanup_token，保护窗为外部总墙钟加 10 秒。远程操作在事务外；迟到返回必须匹配 token，已释放终态不重开。
- 控制子进程只暴露 list/retire，不含 create/execute。凭证经匿名临时文件输入，最多 16 KiB；输出最多 64 KiB，默认 20 秒总墙钟，超时回收进程组。先 kill 已知原 ID，再以原 app/job/allocation metadata 查询一页最多 16 项并清理；仍有下一页明确未确认，不无限分页。
- 未确认且未到期保留占位；到期记 expired_unknown、review_at/review_reason 并允许原 cleanup 释放本地资源投影一次。无实例的空列表不能证明原创建未受理，不授权重建。原业务失败/取消/完成状态不被清理改写。
- 本地释放不是远端终止或账单退款，远端残留仍可能存在。已释放后不高频自动查询；`scripts/observe_external_reviews.py --resource sandbox --limit 50` 用固定截止时间/游标读取审计记录。迟到 create 只补原 sandbox_id 和预期 TTL，不推进父任务。
- 如果尚未创建持久分配记录，协议能证明未调用远端；此时清理无需发网络请求。准备恢复后的新 attempt 仍须原 lease/revision/execution 校验。

## SQL 与容量审查

| 操作 | 上界和索引 | 锁/资源 |
| --- | --- | --- |
| create 意图 | uk_allocation_attempt 单行 | 原 media 锁后分配锁；无网络 |
| 清理领取/状态回读 | 原 job/attempt 唯一键、PK 单行 | 短事务；令牌阻止重复领取；SQL 连接超时仍生效 |
| 后台候选 | ix_allocation_cleanup(state,next_cleanup_at,id)，LIMIT 1 | 只选一行再独立领取，竞争者不追加远端请求 |
| 清理结果 | PK + cleanup_token 单行 | 不改父任务或计费；旧令牌无效 |
| 本地资源释放 | 原会话→media→resource，单行 | phase 从 cleanup 到 done 与减计数/事件原子提交 |
| 异常页 | ix_allocation_review(review_at,id)，LIMIT size+1≤101 | 只读快照截止、键集、3 秒查询上限 |
| 离线回填 | PK 键集每批≤500 | 只改新列，保持旧列摘要 |

不增加 API 查询、Redis 键或轮询频率。子进程数量受原剪辑执行/续办和每实例一个清理池限制，均沿集群预算向下均分；没有每请求新常驻线程或无界队列。SDK 导入增加单次控制开销，需要分别报告测试耗时与真实云耗时；这不是十万用户并发认证。新执行完成及取消清理均使用同一释放协议，不能只测后台路径。

## 部署与恢复

1. 新增用例先跑：真实隔离 SQL 的期限注入、并发、退出/迟到、重复创建、配置失败、资源投影一次释放；真实 SDK 对本地 HTTP 的 GET/DELETE；子进程超时/字节上限；重复迁移保留旧列。随后准备恢复和供应商对账回归。
2. 有界检查活动任务和外部未决，备份代码/配置，Nginx 检查。停止全部数据库写服务后取得维护锁与数据库屏障。
3. 用 `scripts/migrate_sandbox_reconciliation.py --backup-dir <私有路径>` 完整备份并安装新列/索引。备份恢复到空隔离库演练；迁移前后全部旧列摘要相等，重复执行仍校验字段/索引漂移。
4. 发布前必须完成验证、提交并推送，核对远端 commit 后才同步该版本；保存提交树与文件哈希。先恢复 Indexer readiness 再其他服务，核对同类配置、视频仍为 3600、沙箱新值实际生效，再执行线上新增 Case 与恢复检查。不得先发布未提交候选、通过后再补提交。
5. 回退必须停写；保留新列和审计证据，禁止将 expired_unknown 改回允许自动创建的状态。旧代码不理解释放状态，必须补齐状态保护再恢复，不能仅 Git 回退。历史数据、模板和原沙箱身份不删除。

模型网关、原生 Agent 模型调用的未知重试和其他外部系统仍单独跟进，不能把沙箱控制面完成等同于全外部调用机制完成。

## 创建时限增量发布与恢复

本增量无 DDL、配置值、前端或跨服务协议变更，只需发布同一代码并重启两个 Media Worker。先核对媒体/原请求是否可恢复，备份旧代码和正式配置、检查 Nginx；上线后先执行 `RM-SANDBOX-CREATE` 6 条新增用例，再跑原清理/准备/租约回归与全量非付费用例。原数据库、模板和请求身份保持原样。若异常，恢复发布前完整代码树和配置并重启两个 Media Worker；无需恢复数据库，不能为回退修改原 allocation 状态或重发创建。

隔离慢响应基线：真实 SDK 的 0.3 秒读超时仍在响应开始 1.2 秒后运行，测试监督器终止它；修复用真实子进程总期限拦截。新增 SDK 导入成本发生在已准入创建，需记录同负载成功路径耗时；小规模隔离测试只证明边界与原身份安全，不证明十万用户容量达标。API/导演/Indexer/模型网关不增加调用、线程或队列，后续沙箱文件/命令等 SDK 调用仍须分别审查总时限。

同一 loopback 成功响应各 3 次：直接 SDK 1.21～16.31 ms，创建子进程 305.64～324.90 ms，每次均仅一次 POST。约 0.3 秒的固定隔离成本计入原总时限，不新增准入名额；该开销有意用于 SDK 卡住/Worker 退出时可回收，不能据此推断云端延迟或十万用户吞吐。

## 创建明确拒绝增量

固定安装 SDK 的 Sandbox.create 可能在成功 POST 后继续初始化或清理；AuthenticationException/RateLimitException 不能直接表示创建未受理。短命创建子进程临时适配该 SDK 的 post_sandboxes.sync_detailed，记录唯一实际创建回执，结束前恢复函数；不改变宿主 SDK，不新增 HTTP 请求，不重试 POST。只认创建操作的 400/401/429 且无实例身份；201 后异常、500、断流、丢失/超大回执和矛盾实例身份仍为 unknown。此规则不泛化到其他供应商的任意 4xx。

拒绝将原 allocation 的 active/retiring 关闭为既有 retired，cleanup_receipt 保存 remote_outcome=rejected 和固定 http_status/code；无新状态列、DDL 或迁移。UPDATE 按唯一 allocation_token 锁单行，不锁父 media，不覆盖已有 sandbox_id；失租/取消仍只结算原创建。expired_unknown 只补 late_submission_rejection，不能复活。清理旧 token 不能重开 retired，确认拒绝无需远端 list/kill。原媒体 finish→cleanup_done 负责资源计数和事件原子释放，公开事件区分 rejected/deleted/unknown。

拒绝返回具体用户提示且 retryable=false。恢复 allocate 复用原单行读取并在期限判断前恢复拒绝；准备恢复门增加原 job/attempt 单行锁，拒绝入库后即使进程退出也不能进入新 attempt。锁顺序仍 media→allocation；迟到拒绝只有 allocation 锁，不反向锁父任务。普通新建成功不增加 SQL/Redis；准备异常最多增加两次唯一键单行检查，网络仍在事务外。执行池、子进程数量/字节/时限和同角色配置不变，不新增服务，不构成十万并发认证。

新增 8 条 Case，连同原创建 6 条、清理/准备恢复和资源投影回归。安装 SDK 通过 loopback HTTP，未创建付费云实例。发布仅同步代码并滚动重启两个 Media；先新 Case 再既有回归及全量。备份代码/配置并验证 Nginx、实际服务和原任务身份；无前端或配置改动。旧版缺少拒绝恢复保护，回退需保留并处理仍活跃父任务的拒绝账本，不能简单恢复旧版后让它自动重建；必要时停 Media、保留账本并向前修复，禁止回滚历史业务数据。

## 命令流读取超时

统一媒体服务用原 envd 地址和沙箱请求头在短命子进程中执行单条 SDK 命令。SDK 的远端命令超时不保证本地流读取退出。前台命令的本地等待上限为原命令超时加最多 5 秒回执余量，余量不超过供应商单次请求时限。后台只等启动确认，最长为供应商单次请求时限。两者均不得超过所属准备或执行阶段的剩余时间。每个正在运行的编辑槽同时至多一个命令子进程，地址空间 256 MiB，匿名输入 64 KiB，标准输出和错误合计 512 KiB。超时终止进程组，父进程退出触发死亡信号。无新服务、配额、配置、SQL 或 Redis 键。

检查两台 Media Worker 使用相同 SDK 与解释器，部署时随主程序一起发布 sandbox_commands.py。滚动前核对尚在执行、恢复或清理的任务与 attempt，滚动后检查旧工作进程、连接和临时文件已回收。若旧版命令流阻塞，先停止该实例领取新工作，确认所有关联任务已经终结或安全交接，另一台实例可用后才回收空闲旧进程。回退同时恢复编辑入口、运行器探测和命令适配器，不重放任务或重置账本。

观察 sandbox.command.interrupted 的执行类型、异常类型和本地等待上限。关联原任务、原 revision 及启动标志，核查 sandbox_observation_retry、清理与模型账本。准备超时按原流程核对，原分配清理确认前不重建。后台未收到启动回执按 unknown 处理，保留原 execution 与远端原子启动标志。不得据此认为没有扣费或再次生成。
