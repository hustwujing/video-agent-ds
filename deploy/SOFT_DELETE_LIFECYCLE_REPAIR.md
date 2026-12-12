# 软删除与外部请求生命周期修复

真实回归、容量对照与发布结果见本文末尾。静态审查和纯逻辑检查不能代替真实 MySQL、并发、容量或线上验收。本次合并 SSE/媒体归档投影恢复与供应商请求删除保护；前一部分的具体不变量见 [投影恢复](PROJECTION_REACTIVATION.md)。

## 问题与结果

离线重建会归档没有活动权威的 SSE 配额、媒体账号 usage 和类别队列。初始化遇到旧唯一键后应恢复归档空闲投影；有效投影的计数、队首和公平调度时间必须保留。

另一条路径中，供应商提交结果 unknown/submitting 可以伴随媒体 failed 终态。原 API 删除只检查媒体/导演活动及 cleanup；后台随后归档 provider attempt 并释放素材引用，使外部在途量减少、迟到受理回执无法登记。即便供应商已经结束，归档一分钟内的请求也会提前返还速率额度。

修复在 owner/活动任务校验后检查供应商未决状态；后台每批处理与 finalizing 前都检查，包括旧版已经归档的未决请求。延迟删除使用已有 QUEUE_RETRY_SECONDS 和持久游标，不重提、不取消原请求，不释放其上下文引用。确认结算后按原游标推进。已被旧版删除的上下文不能凭空恢复；部署前必须按原请求单独核对该存量，不能把增加计数理解为创建了新的占用。

在途和分钟速率查询包括归档账本，按原索引最多读取配置限额条数，不再 COUNT 整个命中集合；仍在原 provider mutex 内完成准入与 durable request INSERT。迟到受理可更新归档原请求的 task ID/账单补充，但不改变删除标记、不降级终态、不覆盖原 task ID/最终账单，也不赋予旧租约推进媒体任务的能力。

## 跨服务协议审查

| 生产者/消费者 | 权威、身份与协议 | 本次影响与验证要求 |
| --- | --- | --- |
| API / DSH 工具 | media_jobs、sse_connections；原请求去重、owner、CID、lease | 初始化归档空闲投影；有效计数保持。API 删除先锁住有效父对话；所有受理/取消/完成仍用原身份与事务。 |
| API / 后台删除器 | conversations、conversation_deletion_jobs；表名与 last_pk 游标 | 增加未决外部请求保护，409 给核对指引；旧 queued/running/finalizing 作业都覆盖，延迟不推进游标。 |
| generation worker / provider | provider_attempts(job_id,request_key)、原 task_id；media_admission provider mutex | 原请求先落库、最多一次外部提交、结果 unknown 不重提；归档不返还外部并发或速率。 |
| 迟到回执 / 清理器 | 同一 provider 主行和终态不降级规则 | 回执与归档在同一原请求行串行；更新不恢复对话、媒体和引用。旧 Worker 的终态写仍需要当前有效 lease。 |
| editing / generation worker | owner usage、类别队列、media_job_queue、资源计数 | 与入队同事务恢复归档空闲 key，跨类别 running 不清零；领取/取消/暂停/过期接管锁序不变。 |
| Indexer / GC | material_task_refs、conversation_material_refs、material_version_usage | 删除检查先于引用释放，保持 ref→usage 顺序；未决请求不提前丢失恢复所需素材。 |
| Redis / 模型网关 / Nginx | 现有唤醒、短期缓存、能力令牌、独立静态入口 | 无 Redis schema/TTL、消息 payload、能力授权或配置改动；不新增 SQL 回源。迁移期间按统一维护协议停写和恢复，静态资源不变。 |

## 锁、事务与资源边界

- API 删除保持 conversation → deletion job；检查 provider 为 READ COMMITTED 非锁定索引读。媒体终态写需要父对话锁且清空 lease，所以有效 API 删除不会与新的 provider 提交同时越过活动任务检查。
- 后台先锁 deletion job，检查 provider 不取行锁；仍按 ref → usage 释放引用。finalizing 保留原拆事务，先释放作业事务再改对话，避免 job → conversation 对上 API 的反向等待。
- 非锁定检查成立的前提是删除父对话不再受理新任务，晚到 accepted 只把 submitting/unknown 变成 accepted，终态不会重新变成未决；当前代码满足该转换。运维不能任意复活已删除任务或重置终态，此类存量须离线对账。
- 新索引 `ix_provider_conversation_state(conversation_id,state,pk_id)` 使保护查询最多三个状态范围查找与一个返回行；使用 FORCE INDEX，缺少新索引时拒绝执行，不能默默退化成扫描整段历史。
- 全局 provider 准入仍使用同一个锁。现有 `ix_provider_state`/`ix_provider_created` 覆盖索引分别最多返回 PROVIDER_INFLIGHT_LIMIT / PROVIDER_REQUESTS_PER_MINUTE 条（均不超过现有配置上界 10000）。不增加无限 COUNT、JOIN、逐任务轮询或实例专属预算。
- SSE 每个初始化事务最多一个唯一键；媒体按 owner usage → category queue → job projection。归档恢复各字段先读旧 is_deleted，最后恢复标记；活跃计数不能重置。
- 事务失败同时回滚权威、投影、引用与游标；不新增副作用重试。索引 DDL 隐式提交不能靠事务回滚撤销。

## 回归和证据门槛

新增 `tests/check_provider_deletion.py` 的 8 个真实隔离 MySQL selector 覆盖：owner 与未决状态/旧归档保护、删除与迟到 accepted 并发、终态归档与迟到账单并发、分钟窗口前后计数、旧 unknown 外部在途占用、独立连接提交竞争、重复/漂移迁移与执行计划、父删除和 enqueue 回滚。生成执行器只返回受控拒绝，不发起任何付费或远程调用。它属于真实数据库协议回归，不是付费端到端或容量认证。

现有 SSE/媒体 selector 覆盖离线真实重建、零/非零归档、重复初始化、跨类别占用、事务回滚、独立连接入队与领取。原 scoped-delete Case 改为先证明 submitting 阻止删除，再模拟原请求结算并运行有界后台清理；付费 Case 清理也保留 unknown。

修复旧 manifest 遗漏的两个锁序 Case，加上上述 8 个，清单为 195（原有 61、新增 134）；已有 185 个 Case ID/selector 均保持原映射。不调用付费 Case 来验证本补丁。

发布还必须执行原故障 selector、队列/租约/取消/迟到回执/引用释放受影响套件、全部非付费发布门槛，以及独立连接/多进程/API↔Worker 同负载对照。记录最大外部提交次数、权威/投影/资源清理、SQL/锁等待/P95、内存和下一批准入。十万数据、195 个目录项或静态 LIMIT 都不能当作十万用户容量通过。

## 部署顺序与恢复

1. 读取原故障及所有在途 turn/media/provider/cleanup，核对归档投影没有有效 reservation/queued/running 权威；核对旧版已归档的未决 provider，保存原 request/task ID 脱敏对账记录。容量恢复不通过清零或重提。
2. 在指定 Git 工作目录应用完整候选，完成真实回归、SQL 清单、同负载基线、配置检查，显式暂存并提交推送，核对远端 SHA。备份正式配置、代码及 Nginx，执行 Nginx 检查。
3. 本次合并发布有索引变更，不能仅滚动上线依赖新索引的代码。按照 maintenance.offline 协议停止全部写者并取得本机/集群屏障；确认停写授权和已受理任务的恢复记录。执行 `scripts/migrate_provider_deletion_guard.py --backup-dir <新的私有备份目录>`，先完整备份、再增量建索引、比对原业务数据摘要（仅排除持续心跳的 database_maintenance 操作租约表）。该脚本不重建投影、不清空请求、不改状态。不要为新增一个索引重跑整库最终迁移。
4. 缺失索引时创建；已有精确列序/非唯一/可见 BTREE 索引时无操作；同名结构漂移直接拒绝，保留备份。DDL 失败停止切换；隔离空库恢复演练是必需项。
5. 用 scripts/sync_local_deployment.py 同步确切提交；按服务依赖恢复全部写者，所有同类型实例使用相同代码/配置。前端未修改，无需重新发布静态目录。
6. 验证实际索引/配置、所有 PID/健康、原 SSE 与媒体受理失败路径、删除保护/回执/计数；逐任务核对接管 lease、checkpoint、原 task ID、产物与 cleanup，没有重复生成、丢任务或引用提前释放。

回退代码时保留新增兼容索引和全部权威行，不删除 reservation、不重置计数、不恢复父任务。旧版仍有本文缺陷，回退不等于修复；发生迁移数据疑义时遵循已验证空库恢复流程，不以 Git 回退冒充数据库恢复。

## 2026-12-12 发布验证

本次会话已恢复数据库、systemd 和指定 Git 工作目录访问。发布前只读核对：活动 turn、media、未决 provider、待清理沙箱均为 0；23 条归档 SSE 配额、62 条归档媒体账号 usage 均没有对应活动权威记录。首页、健康、limits、admission 均返回 200，Nginx 检查通过。

- 159 项纯单元测试通过。首次运行误继承生产素材同步配置，3 个纯逻辑调用缺少素材绑定；使用该层测试的离线素材配置后全量通过，生产配置未变。
- 154 项非付费普通真机回归通过：8 项供应商删除/回执、28 项队列并发、7 项最终协议/维护，以及 111 项跨 Worker、故障注入、浏览器、分页、优先级和扩展真实依赖测试。
- 新索引迁移实际执行完整备份、重复迁移、空隔离库恢复与再次迁移，53 张业务表原列摘要完全一致，12 个触发器保留；索引漂移拒绝和 2,000 条历史请求的覆盖索引执行计划通过。
- 729 条 SQL/DDL 的源码与周边逻辑摘要、规范链接、运行配置检查通过。新增索引和查询边界没有改变 Redis、租约或外部提交身份。

完整机器结果保存在私有 `.data/continuous-observation/soft-delete-*.json`、对应测试日志及迁移备份中，不提交用户数据或凭证。十万结构基准与十万真实 HTTP 身份到达分别报告；受控外部执行器不证明真实供应商吞吐。

### 同负载结构基准

相同宿主、MySQL、配置和每类 100,000 条数据，顺序执行原版 `9fe5ca4` 和修复版；每版均为 16 个真实连接并发领取 16 个唯一会话，全部成功。下表为 P95 毫秒，SSE 包含准入和释放：

| 路径 | 原版 | 修复版 |
| --- | ---: | ---: |
| 导演领取 | 5.7 | 6.486 |
| 媒体领取 | 5.941 | 5.85 |
| SSE 准入/释放 | 11.371 | 11.147 |

媒体和 SSE 路径未出现延迟增长；未修改的导演领取 P95 波动 0.786ms，唯一领取数和配额不变量均不变。该数据结构基准与下面的十万用户 HTTP 到达测试口径不同，不用于冒充十万并发执行。

### 十万真实 HTTP 身份到达对照

两版均为隔离 MySQL、Redis、2 API、4 Nginx worker、3 受控执行器、32 个负载进程，同配置和混合 sandbox/image/video 任务；100,000 个真实 HTTP 身份到达，4 个 Chromium 页面抽样验证等待草稿、刷新、交付与下载。没有调用付费生成或云沙箱。

| 指标 | 原版 | 修复版 |
| --- | ---: | ---: |
| 到达窗口（秒） | 6.993 | 6.992 |
| 202 受理 | 3 | 3 |
| 503 受控等待 | 99997 | 99997 |
| 传输错误 | 0 | 0 |
| 完成 / 后续准入 | 3 / 1 | 3 / 1 |
| API RSS 峰值（MiB） | 158.32 | 147.77 |
| MySQL 探针峰值（ms） | 1.705 | 1.344 |
| 清理后活动/资源计数 | 0 / 0 | 0 / 0 |

原版首次尝试因独立 worktree 缺少 Playwright 模块路径中止浏览器验收；修正测试进程 NODE_PATH 后从干净隔离库重跑通过，该失败证据保留，没有改成通过。两版有效结果均无传输错误、重复提交或资源计数残留，等待用户在资源释放后进入。修复版发布门槛合计 156 项非付费 Case 通过；39 项涉及真实模型、云沙箱或付费生成的 Case 本轮未运行，不计入通过数。此对照验证限定负载下的准入、周转和资源边界，不证明十万人同时执行或供应商吞吐。

### 线上发布与验收

实现提交 `0678447b03f2c156c997eeb9e772adf3ecc3a5ff` 已推送 GitHub，并于 2026-12-12 15:43（北京时间）完成迁移和服务切换。Git HTTPS 传输不可达时使用 GitHub Git Data API 推送相同 blob/tree/commit SHA，更新 main 前核对原父提交，未强推。

- 停写前再次确认无活动 turn/media、未决 provider 或待清理沙箱；正式配置、旧代码和入口配置已留在私有 release 目录。
- 生产库新增精确覆盖索引；迁移前后 62 张业务表原列摘要一致。该次生产快照在空隔离库完整恢复、摘要一致，12 个触发器保留；恢复库已删除。没有重建全库投影或重置业务计数。
- 11 个业务服务实际 PID 均在发布后启动、状态 active；Indexer ready，revision 166，无落后。同类型实例的实际 XIAOBAI 配置完全一致，正式配置文件与备份逐字节相同。
- 427 个跟踪文件与发布提交一致；首页、JS、CSS、healthz、limits、admission 均为 200，静态资源继续由 Nginx 独立服务。Nginx 检查通过，既有另一站点重复 MIME 类型提示不影响本次配置校验。
- 真实登录/API 验证归档 SSE owner/conversation 恢复、事件响应及释放；真实 SQL 验证归档媒体账号重新入队和事务回滚；真实 HTTP 删除验证 unknown 请求返回 409、原请求迟到 accepted 可保留、结算后允许删除。仅使用自有测试记录，无外部生成调用。首次连续删除探测触发正常写入平滑限流，按间隔从干净 fixture 重跑通过，限流配置未调整。
- 最终只读投影审计 0 error、0 warning，素材检索 revision lag 0；活动 turn/media 0，自有测试记录与隔离数据库清理完成。历史用户请求未取消或重提。

发布证据和回退材料位于 `.data/releases/soft-delete-0678447-20261212-154246/`；公开报告不包含备份正文、凭证或用户数据。后续报告提交只同步文档，不重启已验收服务。
