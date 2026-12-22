# 历史供应商未知请求人工关闭

仅适用于历史非直连记录。用户明确要求清理已无法对账的历史未知请求时，使用 `closed_unknown` 停止本地占位。该状态不证明上游未接单、失败、取消或未计费；不能将清理报告当作账单。普通软删除仍不释放 submitting/accepted/unknown。自动超时、模型和在线 API 均不能启动此转换。

## 状态与影响范围

- `unknown → closed_unknown` 仅由 [离线脚本](../scripts/close_unknown_provider_requests.py) 执行，父媒体任务必须终态、无租约且非 cleanup；原请求必须无 task ID，完整行 SHA256 与私有授权清单一致。
- 保留所有原列，只有 state、receipt 中 administrative_closure 及自动更新时间改变；原错误、请求键、素材、用户历史和 is_deleted 不变。audit 记录操作 ID、授权引用、原摘要、时间和 `side_effect_state=unknown`。
- API 对话删除与媒体供应商准入沿用原状态索引，关闭后不再阻断删除／占用在途，但创建时间不变，仍计入原一分钟速率。没有新增 SQL/Redis 热点、配置或服务。
- 停写脚本在原事务中检查已锁定的回执。含 `direct` 标记的记录一律拒绝，整批回滚，禁止抹去标记后重试。历史人工关闭仅保留审计，不再有旧执行器接单。
- 直连原请求在本地名额截止时由 `direct_execution.expire_occupancy` 进入 `expired_unknown`。按状态索引和主键分有界页释放到期占位，保留原请求键。冻结与交付独立结算，禁止用占位释放认定供应商收费或用户应付。
- 直连进程退出、旧租约迟到、重复恢复均不能为该意图再发 POST。迟到的受理和成功回执用原身份写回 `late_reconciliation` 和内部观测，保留首次上报，不能重开占位、重复核销。回滚前暂停维护操作，保留原记录及审计，按原订单继续核查。

## 操作与恢复

1. 有界检查活动任务、原请求、租约、sandbox/cleanup，读取准确目标完整行生成私有清单：`operation_id` 为 32 位十六进制，`authorization` 为明确用户授权引用，`requests` 为最多 100 个 `{pk_id,sha256}`。SHA 使用脚本 fingerprint。清单和用户数据只留 `.data/`。
2. 先验证、提交推送部署代码；备份原代码、正式配置和 Nginx 配置，执行 `nginx -t`。前端无变化。
3. 停全部 `maintenance.WRITER_UNITS`，进入 `maintenance.offline()` 获取本机排他锁、SQL advisory lock、集群维护屏障，排空 SQL 客户端。先用 `maintenance.snapshot` 完整备份，空隔离库恢复并比对行数/原始摘要，再执行 apply；脚本 CLI 也强制在 apply 前备份。
4. 验证准确清单全部 closed_unknown、未指定记录未变、原行除允许列外一致、历史数据摘要一致、未决量减少对应数量。任何前置不符全部回滚；重复同一 operation_id 幂等，其他操作不能覆盖已有关闭记录。
5. 恢复原服务，优先执行新增隔离 Case 与受影响 provider/删除/容量 Case，然后核对健康、实际配置、未决列表和原任务。继续有界监控，不向供应商提交、取消或发送通知。
6. 数据恢复仅在停写维护屏障内进行：完整备份先恢复到空隔离库；若需撤销本次关闭，必须重新核对目标仍为本次操作且无新增迟到证据，然后按原行恢复。不得覆盖期间新增回执，不得仅回退代码把未决身份丢掉。失败保留备份和停写现场。

## SQL 与容量审查

| 语句 | 索引／最坏行数 | 锁与契约 |
| --- | --- | --- |
| 清单 SELECT provider_attempts WHERE pk_id IN (...) LIMIT 101 FOR UPDATE | PRIMARY，最多 100 个准确键 | 仅维护屏障内；不扫描历史，行摘要覆盖所有原列 |
| 父任务 SELECT media_jobs WHERE id IN (...) LIMIT 101 FOR UPDATE | id 唯一键，最多 100 行 | 仅离线检查，排除所有在线写者；不改变父任务 |
| executemany UPDATE provider_attempts WHERE pk_id AND state=unknown AND task_id IS NULL | PRIMARY，每次 1 行，共至多 100 | 显式离线有界批次例外，同一事务 CAS；逐条更新审计内容，失败全回滚 |

维护脚本单进程，最多 200 行锁、100 次 PK 更新，锁等待 5 秒、SELECT 3 秒；读清单上限 128 KiB。完整备份与原始摘要沿用流式读取，内存不随历史增长。十万用户入口、任务配额、同角色配置和多实例全局 provider mutex 均不变。执行受影响多进程额度测试，不能把本次 12 条历史清理冒称新十万用户压测。

## 针对性验证

[ProviderClosure](../tests/check_provider_closure.py) 四个真实隔离 MySQL Case：释放在途但保留速率历史／幂等，变更回执及活动父任务阻断整个批次／拒绝无维护锁，迟到回执和错误恢复仍不重提／不覆盖计费，完整备份恢复及索引访问路径。原 provider 删除竞态和多进程域预算继续回归。所有外部执行受控，不消耗供应商额度。
