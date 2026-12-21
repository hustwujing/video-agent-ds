# V6 定向视频审片原请求保护

本次修复阻止 `read_video` 在请求超时、结果未知或已完成响应无法解析后自动切换模型。审片仍由用户明确触发；没有恢复生成后的默认语义审片。实际回归使用自有 MySQL、TLS loopback 服务、FFmpeg 与子进程，不发起生产或付费模型请求。

## 权威与调用边界

- 复用 `discovery_model_attempts`，新增 `kind=video_review`，父任务必须为准确的 `video_read`、原有效 lease、running 且未取消。没有新增表、列、服务或队列。
- 一个原审片 job 最多一个模型请求。这是工具协议，不能通过改输入、改模型、换 Worker、租约恢复或备用路由增加请求数。不同输入命中已存在原请求时明确拒绝。
- 请求摘要覆盖实际 messages、model、输出 token、endpoint 与流式配置；媒体内容在 SQL 事务外计算摘要，账本不保存大段内联媒体。完整有界响应文本先以原 request_key 落账，再进行语义 JSON 解析。
- 相同输入的 completed 仅复用原文本，重新解析不调用模型。started、unknown、expired_unknown 均不重发。请求键同时传入真实 HTTPS `X-Client-Request-Id`；它用于关联证据，不假设供应商提供幂等或查询能力。
- `reference_analyze` 共享的视觉调用保留已有 reference_analysis 账本。只有当前 `invoke` 上下文中准确的原 request_key 可以进入共享 transport；单凭参数字符串不能绕过账本。
- 生产真实审片没有 job 身份即拒绝。离线 FFmpeg 检查及显式测试 invoker 不调用外部模型，不获得付费权限。

## 容量与期限

审片与发现、参考分析共享既有 `DISCOVERY_MODEL_INFLIGHT_LIMIT`、`DISCOVERY_MODEL_REQUESTS_PER_MINUTE` 和 SQL admission mutex，不按 Worker 数扩大。单次输出受 `VIDEO_REVIEW_MAX_OUTPUT_TOKENS` 控制；响应文本还受共享 vision 的完整响应上限及账本 256 KiB 上限控制。`VIDEO_REVIEW_TIMEOUT_SECONDS` 从原 `media_jobs.started_at` 计算，包含媒体准备；reserve 或恢复不重置期限，HTTP 使用剩余总墙钟。

锁顺序保持 conversation → 原 media job → 原 job 的有界请求行 → 全局 model admission。单审片读取至多两条原请求（协议上限 1 加越界探测）；全局 in-flight 和速率查询分别由现有 state、ctime 索引及限额 LIMIT 截断。不增加循环查库、跨表 JOIN、轮询或每帧 SQL。HTTPS、文件处理与大对象摘要均在提交后或 SQL 锁外进行。

本次新增入口限制减少未知后的重复调用；专项并发/规模计划不冒充新的十万用户压测认证，既有完整容量证据仍单独保存。

## 失败与恢复

| 事实 | 持久/用户状态 | 后续动作 |
| --- | --- | --- |
| 原 lease 失效、已取消、原期限耗尽、预算拒绝 | 明确未发送；原 job 不变 | 不发 HTTPS，不自动换路由 |
| reserve 已提交后进程退出 | 原 started/request_key 保留 | 阻止新请求，核查原身份 |
| reserve后但POST前进度检查失败 | failed/none，真实HTTP请求数0 | 保留原失败，不重新发请求 |
| HTTPS 500/502等未明确拒绝 | unknown，原request_key和全局占位保留 | 不推断未受理；只核对原请求 |
| finish_reason=length | failed，错误副作用completed；没有完整可用正文 | 保留原错误，不重试或制造语义通过 |
| 请求上传后超时/连接中断 | 原 unknown；停止重试 | 有原回执时只结算原请求，否则明确待核查 |
| 完整文本已返回但 JSON 无效/缺任一请求rubric项/结论未知 | 账本 completed，结构化 result_validation/completed | 原文留存；不能正则拼出 pass/warn，不能改模型重试 |
| 完整文本返回，首次落库失败 | result_storage/completed，表示外部返回，不表示本地任务成功 | 最多一次按同 request_key、同文本重落 SQL；不重发 HTTPS |
| 连续两次落库失败 | receipt_unconfirmed；原账本围栏保留 | 禁止新请求；核实并按准确原回执结算。没有原文证据时不能编造回执 |
| POST后进度落库失败或失租 | ERROR记录原请求；继续收集并落原完整文本 | 父任务发布仍须原lease；不能发布过期结果 |
| 取消后迟到完整文本 | 只补原请求事实 | 原父任务保持取消，不发布新产物/执行依赖 |
| 未决占位到期 | expired_unknown，可能保存原迟到文本 | 只释放本地占位，不恢复请求或授权 |

审片异常不再退回“技术体检完成”来冒充语义结果。明确 `offline_only` 仍可生成标记为技术检查的报告。

## 日志与过程验收

`video_review.request_reserved/request_rejected/request_failed/result_invalid/receipt_unconfirmed/progress_failed` 记录原 job/request_key、固定原因、机器错误码/阶段/副作用状态以及实际 `used/limit/remaining_ms/output_budget` 等有界数字；不输出模型正文、图片、视频或凭证。Worker 继续按宿主真实身份转发这些 CLI 原日志，不能接受子进程覆盖会话身份。

`tests/check_v6_video_review_requests.py` 的 `VideoReviewRequests` 使用统一 `DirectToolEvidence`；策略在 `tests/v6_video_review_policy.py`。实际调用、原 HTTPS 请求键、SQL 原行与三个真实断言分别引用原始日志 SHA。外层 `run_unit` 必须独立采集，不能仅凭 unittest OK 或内层 claim 声称过程通过。所有故障仅在隔离夹具注入，缺日志保持 needs_review。

## 发布与回退

先停全部写者、保留完整数据库备份，再使用原 `scripts/migrate_storyboards.py --backup-dir <私有新目录>` 的维护入口。该迁移只接受已知 V5、前一 V6 或最终准确注释，未知结构/注释漂移在任何持久 DDL 前拒绝；所有历史原列与数据摘要必须相等。没有长期在线旧协议双读。

V5 已部署的原请求对账迁移把 `unconfirmed_until` 追加在 `mtime` 后，而新建库声明将其放在 `error` 后。离线分镜迁移仅接受这两个准确完整布局：从当前 MySQL 临时表的规范 DDL 构造唯一 V5 变体，只移动该列定义的位置，其他列顺序、类型、精度、默认值、索引和表选项仍完整比较；已声明的旧注释仍按原白名单处理。禁止排序所有列来忽略未知漂移。

无需对账本做物理重排：`shared/v4_schema.py` 的运行结构校验检查列名集合及索引列顺序，账本查询按显式列名和字典结果访问。保留这份准确旧物理布局不会引入在线旧协议分支；迁移只更新原已授权的两列注释，不改原请求身份、状态、回执、期限、软删除或审计时间，也不重发模型请求。错误诊断只含准确表名、已知列名、预期/允许 V5/实际列位置或结构差异类别，不含用户行或 DDL 正文。未知漂移在任何持久 DDL 前拒绝，服务继续停止。

发布修复由正常提交、推送、同步流程交付，再执行上述维护入口，不能直接改线上脚本或绕过检查。DDL 仍隐式提交；失败保留完整备份，不能用 DML 回滚宣称恢复。隔离验收位于 `tests/check_v6_storyboard_migration.py`：精确 V5 布局带 completed/unknown 原回执与固定微秒时间、软删除记录，两次重入和当前运行结构校验；错误位置、精度、索引、注释四类漂移均保持原表不变且不创建缺失分镜表。原备份/空库恢复及规范布局测试同时回归。私有原日志、独立过程复核和 8 个原 SQL 调用点的实际执行/字典查询 EXPLAIN 保留在 `.data/source-migration/v6-storyboard-layout/`；这里只证明隔离维护契约，不冒充生产迁移成功或云验收。

同步所有媒体 Worker 的同一代码/配置；无需新增服务。旧 code 回退不得抹去 video_review 请求行、completed 文本或未决身份。恢复生产前重新检查 active job/lease/未决请求；此文档不授权重放历史失败模型请求。

实际执行记录与 SQL 计划保存在私有 `.data/source-migration/v6-video-review-*`；发布汇总必须区分业务、过程门、执行计划估算和 ANALYZE 实际行数。

## 本轮实际证据

- 26 项新专项均真实执行通过；外层统一 runner 最终逐项过程 passed。首轮23项 passed，其余3项明确保留初始失败/待核查记录，再按最终 transport phase、实际截断字节数及同步后的失租注入精确复测，3项全部 passed；没有扩大未知错误放行范围。
- 12 项 SQL观察/迁移/参考分析回归通过，21个SQL调用点全部实际执行；SELECT/UPDATE均收集真实 EXPLAIN FORMAT=JSON。另原审片 provenance 2项、原发现账本10项通过，原有单调用次数与保真断言保留。
- 10,000历史请求加160活动请求的实际 ANALYZE：原未决IN查询扫10,001行；改为同一SQL两个等值分支后各读1行。原job读取强制idx_discovery_job，LIMIT2实际读2行；全局占位64+64、速率100均按索引上限截断。UPDATE使用真实EXPLAIN及等价只读谓词ANALYZE，未冒充UPDATE实际扫描计数。
- 私有证据目录为`.data/source-migration/v6-video-review-sql/`：`process-v1.json`、`process-v2.json`、`process-final-summary.json`、`actual-plans.json`、`bounds-before.json`、`bounds-plans.json`和`final-review.json`。原初次失败日志不覆盖。所有SQL均在随机自有库；TLS为本地受控服务，不代表付费供应商或自主Agent验收。

复现业务专项：加载私有MySQL凭证后显式设置`XIAOBAI_DB_HOST=127.0.0.1 XIAOBAI_DB_PORT=13307 XIAOBAI_REDIS_URL=''`及自有`XIAOBAI_DATA/TMPDIR`，以`PYTHONPATH=.:tests:dsh-worker .venv/bin/python -m unittest check_v6_video_review_requests`执行。统一过程使用最终manifest中`VideoReviewRequests`的26个selector和`tests/v6_video_review_policy.py`，由`run_unit`独立采集；不能只把上述unittest成功当过程门通过。

## 2026-12-21 评分和题号协议

画面与动作题干、五档标准、输出指令和数值校验统一为 0 到 4 分，4 为最高分。模型应按题号给出一层 answers。对于 score、noul 分组，每个成员必须能按本次原始题表唯一定位，题型一致，且与直接答案没有重复。归一化后仍执行完整性、有限数值、置信度、概率和原判定校验。重复 JSON 键、空组、未知组成员、错型、缺项和越界都不能补成通过。原始回执和用量不变。

分数缺失或越界时沿用 video_review_result_invalid、result_validation、completed 和原排查编号，提示评分要求及人工核查路径。无效回执不自动重发、不改分或切模型。发送内容参与原请求摘要，部署或回滚后恢复旧任务若摘要不同仍由原围栏拒绝。历史任务不重判。

只替换两台媒体 Worker 共用的审片 CLI 模块，新子进程读新版本，已启动的子进程继续完成。发布前检查在途审片及请求，发布后核对一次原请求、报告、回调与清理。原模块可原子恢复。无迁移、配置或准入变化，不修改服务端并发与模型调用预算。
