# 导演模型请求生命周期

导演仍由现有 DSH Worker／共享 Harness 执行，不新增服务。HTTP 转发器只做准入、身份登记、期限与回执；不调度业务工具，不改变“会话存在时立即追加用户输入”的协议。

## 原请求与错误

- `/v1/messages` 在 POST 前将 `request_id/conversation_id/input_id/lease_token/request_hash/unconfirmed_until` 提交到 MySQL。实际消费的追加输入由原生 `X-Xiaobai-Input` 提供；校验原会话、父租约、运行状态和取消标记后准入。
- 全局 `director_model_capacity` 单行串行准入。锁顺序为容量行 → conversation → 实际 turn；事务内无上游调用。结果写入只锁原请求，不修改父任务或当前租约，不形成反向持锁。
- `started → completed/rejected/unknown`。连接建立前失败或明确 HTTP 400/401/403/404/422/429 拒绝属于 rejected；POST 后断连、5xx、缺少终止事件或超时属于 unknown。同步 Messages API 没有已确认可用的原结果查询接口，不编造 GET 或以重发探测结果；保留供应商 request-id 供原请求核对。
- 同一实际输入有 started/unknown/expired_unknown 时，即使正文或租约变化也禁止新付费调用；已完成的相同正文也不重复提交。明确拒绝可以有限重试，每输入最多 200 次尝试。不同新输入仍走正常准入。
- 上游 unknown 转为不可自动重试的 400；部分 SSE 断流后即使 SDK 再尝试，本地账本仍挡住第二次 POST。message_stop 或完整 JSON 终态先落账，再发布给客户端，避免下一步与结算竞态。
- 既有 Media Worker 对账循环每轮最多过期一条导演模型记录。默认 1800 秒仍未确认变为 expired_unknown，只释放本地名额，保留原请求和 review_at；不意味着远端终止、取消、退款或允许重放。归档不提前释放，迟到结果不能重新占位或推进父任务。
- 导演执行结束或异常时，按原 conversation + lease 一次有界查询识别根输入／追加输入的未决请求，发布 `director_model_outcome_unknown/model_request/retryable=false/side_effect_state=unknown`。日志含原请求号、实际输入号、HTTP 状态、已收字节数、耗时、异常类型和最多 8 个不含源码／参数的堆栈位置；不输出凭证或原始供应商错误正文。

## 资源和 SQL 边界

| 边界 | 默认及实效 |
| --- | --- |
| HTTP 入口 | 集群 32，按 CLUSTER_DSH_HARNESS_COUNT 向下均分；创建线程与读取请求头前检查，超额 503；监听 backlog 4 |
| SQL 未决占位 | 集群 24，started/unknown 包含软删除；扩容不放大 |
| 请求接收 | 请求头和正文共 15 秒，正文最多 16 MiB |
| 调用期限 | 总墙钟 180 秒；连接 8、写 45、读 180 秒均不超过剩余总期限；Timer 关闭上下游 socket，心跳不续期 |
| 响应 | 最大 16 MiB，单次读取 64 KiB、单行 SSE 解析最多 512 KiB |
| 原请求期限 | 1800 秒，配置校验大于请求总期限加 15 秒结算余量 |
| 异常浏览 | observe_external_reviews.py --resource director_model；现有稳定游标及最多 100 条页面 |

计时器能终止 socket I/O，不能强行中断 Python 原生 DNS 解析或数据库客户端调用；这些另受系统解析器、DB 连接／读写／锁超时约束。入口线程预算仍限制阻塞数量，SQL 已提交身份仍可在进程退出后到期释放，不将“客户端超时”宣传为任意底层函数已停止。

新增表均为自增聚簇主键、业务唯一键及 is_deleted/ctime/mtime。单次准入按唯一键读容量、conversation、turn 各一行；input_state 检查一条，input_hash 最近一条，input 请求数最多 DSH_MODEL_REQUEST_LIMIT，pending 最多 DSH_MODEL_INFLIGHT_LIMIT。expiry 通过 state/unconfirmed_until/id 索引每轮锁一条；execution 按 conversation/lease/state/id 最多一条；异常浏览通过 review_at/id 稳定游标。无 JOIN、OFFSET、无界 COUNT 或循环逐输入查询；Redis 协议未改变。

十万用户仍先受原消息持久准入、队列和集群导演预算保护，不能直接变成十万模型线程／SQL 请求；本次测试覆盖两个 OS 进程的共享 SQL 门、入口饱和后恢复、未知释放后下一用户进入、取消／接管／进程死亡。此证据不构成十万真实用户到达认证；不以数据库条数或配置值代替全量容量验收。

## 发布和恢复

用户本次要求部署测试后提交：先冻结 candidate tree 和全部跟踪文件哈希，部署后先执行新增 Case，再相关回归，成功后提交／推送并核对同一 tree；不覆盖并行窗口提交。

1. 有界检查活动任务、租约、外部在途；等待原已受理任务完成，不取消或重复提交。备份代码、配置和 Nginx，先 nginx -t。
2. 停 API、全部导演／媒体、Indexer、网关写者。持 maintenance.offline 的本机锁、集群维护屏障和数据库 advisory lock，完整快照后执行 scripts/migrate_director_model_requests.py。迁移只新增两表，发现结构漂移即停，不覆盖旧结构。
3. 完整快照恢复到空隔离库，重复迁移两次，对全部旧业务表的原列逐行摘要校验。历史模板、数据和外部原身份不改变。
4. 同步全部生产者消费者；全部同类服务配置相同。Indexer 实际子进程（不是 service_runner 父 PID）ready 且 revision 追平后恢复业务写者，验证健康、实际环境与跟踪文件哈希。此次不改前端内容，不切静态目录。
5. 新增 27 条正式 Case 使用真实 MySQL/TCP/原生 SDK/进程，故障上游与期限注入仅限独立夹具；不向用户或付费供应商重放任务。然后执行追加、共享 Harness、模型／沙箱／供应商相关回归。分别记录通过、失败、跳过和证据版本。

恢复采用保留新账本的前向修复；旧代码无法保护新未决请求，不能直接回退业务写者。必要时保持写者停止，保留所有新增原身份和备份，先对账后修复。空库 restore 是恢复演练，不授权用旧快照覆盖线上已新增数据。

配置校验同时要求每 Harness 的 HTTP 入口份额覆盖 Group 实际分配的会话上限，防止配置不匹配让已准入会话被永久限流。四会话／单 Harness 协议夹具显式声明一个 Harness；生产所有实例仍使用相同集群部署数。

## SSE 结束边界与原生错误证据

结束判定以完整 SSE 事件的空行分隔符为准，支持 LF/CRLF 和多行 data；仅收到 message_stop 的 data 行不能落 completed 或提前关闭上游。终止事件完整后仍先落原账本，再交付分隔符，避免客户端下一步与结算竞态。每事件最多 512 KiB，整体响应、原请求期限与入站并发预算不变；缺失分隔符或超界仍为 unknown，禁止重放。

隔离真实 TCP/原生 SDK 已复现旧实现将两个换行拆包时 STREAM_CLOSED：上游只收到一次请求，账本却已 completed；修复后相同输入正常完成并生成检查点。新增 LF/CRLF、截断、结算顺序、帧大小和原生故障诊断用例。线上两条历史 dsh_execution_failed 因旧 INFO 未保存具体原生错误，不能追溯断言同一原因；不改写原终态或重发付费请求。失败通知在 INFO 保留原生码，选取的脱敏消息落有界私有证据，不增加正常成功路径的 SQL 或远程请求。

## 上游拒绝诊断修正

线上曾出现已知 HTTP 400 被转为固定 director_model_rejected，导致原生 SDK 与私有日志看不到原原因。修正只为已知拒绝保留受控结构化错误，16 KiB / 2 秒读取边界、脱敏 message 至多 4096 字、私有摘要 280 字。未知仍禁止重放，成功流不增加 SQL 或诊断读开销。已丢弃的历史错误正文无法还原；不能据错误出现在压缩之后就宣称压缩根因已证实或原 400 已解决。

无 DDL、配置或前端变更；连同生成拒绝修正滚动更新所有同类 DSH／Media 实例，保留原账本与活跃任务原身份。冻结候选哈希、备份代码配置、Nginx 检查；部署先执行新增针对性 Case，再受影响回归，核对实际配置、服务恢复和任务接管。恢复保留新增 JSON 证据，不覆盖历史数据；旧版会重新误分类，因此优先前向修复。
