# 故障恢复与并发审计

按[全局契约](standards/07-errors.md#全局错误传递契约)从[用户场景](SCENARIO_ERROR_CONTRACTS.md)反查[HTTP 回执](API_RECEIPTS.md)与[内部边界](ERROR_CONTRACTS.md)。下表给出代表性关联。每项变更逐行判断适用性，不能只查已列的场景。新增维度顺序追加。

| 编号 | 维度 | 场景 | 注入 → 必须观察到的结果 | 测试入口 | 状态 | 证据范围或缺口 |
|---|---|---|---|---|---|---|
| R01 | 正常对照 | S06,S07 | 有结果及合法空结果 → 与坏页、来源缺失分别呈现 | check_cross_layer_failures.cjs | 待审 | 补齐各来源空结果对照 |
| R02 | 明确拒绝 | S01,S02,S10,S11 | 权限、限流、队满、审核 → 具体原因与受理事实一致 | check_cross_layer_failures.cjs | 部分 | 图片限流拒绝、视频受理未知及原任务审核失败采用直连适配器注入，音频与音乐仅核对界面样例 |
| R03 | 协议异常 | S03,S04,S08 | 空、断流、非 JSON、缺字段或类型错误 → 保留阶段和责任来源 | test_child_error_contract.py | 部分 | 缺产物已有隔离证据，各协议仍需分别验证 |
| R04 | 身份异常 | S02,S13 | 错配、重复回执 → 不清错误会话的草稿，不重复接续 | check_submission_errors.cjs | 待审 | 补跨会话错配及重复确认 |
| R05 | 网络异常 | S05,S14,S15 | 连接失败、超时、半包 → 分阶段处理，坏事件不推进游标 | check_live_client.cjs | 部分 | 已验证坏流重连，待补上传和下载中断 |
| R06 | 外部副作用 | S09,S10,S11,S12 | 发送前拒绝、发送后失联、已受理、迟到 → 原身份对账，不重复付费 | check_provider_outcomes.py | 部分 | 受控供应商证据，待补跨实例迟到 |
| R07 | 批量执行 | S07,S09 | 并行部分失败及依赖阻断 → 已成功产物可用，阻断项可定位 | check_image_dependencies.py | 待审 | 补重启后逐项核对 |
| R08 | 连续故障 | S12,S15 | 执行后发布、通知或清理再失败 → 主因与附加异常分别保留 | check_cross_layer_failures.cjs | 部分 | 已验证执行与发布双错，待补清理组合 |
| R09 | 进程退出 | S03,S15 | 提交前后退出、失租接管 → 事件唯一，旧持有者不能写回 | test_history_crash_replay.py | 部分 | 已验证独立写入进程，待验真实 Worker 接管 |
| R10 | 操作竞争 | S02,S13,S15 | 双击、取消、追加、切换会话 → 原身份唯一，迟到响应不覆盖当前操作 | check_cross_layer_failures.cjs | 部分 | 已验取消迟到提示，待补并发组合 |
| R11 | 状态恢复 | S01,S13,S15 | 刷新、重连、跨页、重新登录 → 原终态和编号一致 | check_pagination_client.cjs | 部分 | 同页已验，确认与失败分处不同页及重新登录待验 |
| R12 | 高并发 | S02,S06,S15 | 十万到达、缓存竞争、依赖故障与恢复 → 准入有界，回源受控，容量恢复 | run_ultimate_100k.py | 部分 | 到达及准入恢复已有证据，待补依赖故障叠加 |

## 证据登记

按变更记录版本、场景与维度、正常对照、故障点、替代层、脱敏请求关联、实际调用次数、受理与重试依据、持久化和事件、实时与恢复后的用户结果、资源峰值和剩余缺口。无关项写明理由。真机另附过程日志与实际工具路径。严禁用真实用户请求制造故障。

待审表示尚缺该组合的验证。部分表示只验证了所述分支。全部适用分支验证完成并经评审后才能标通过，最后一列须链接仓库内脱敏证据文档。运行 python tests/check_coding_standards.py 检查登记和链接，行为仍需单独执行测试。

## 直连生成付款

提交结果未知先按原审批、原报价查媒体任务和积分交易。不可换键重提。取消或排队超时时，无法证明整批未启动就阻断批量释放并核查原证据。账户或清单冲突整体回滚，不向用户宣称已解冻。已启动、迟到成功与平台成本见[故障矩阵](checklists/credit-fault-recovery.md)。

## 直连原单与资源隔离

R05、R06、R10 的[首次发送边界](../tests/check_direct_send_fence.py)分别在 TLS 后触发独立解冻、真实队列接管和续租中止。受控日志 `media.direct.submit_fenced` 按原任务、目标、尝试和请求关联。`error_code=direct_send_fenced`、`error_phase=submission`、`side_effect_state=none`、`actual_bytes=0` 仅描述本次 HTTP 写入。原因分别为 `hold_limit`、`lease_limit`、`renewal_lost`，缺失时限为 `missing_send_limits`。已提交意图仍按可能在途处理，禁止重发。独立核对解冻流水、接管身份、待核成本和回环实收字节。

R05、R06、R07、R08 的[重复校验退避](../deploy/providers/direct-dispatch.md#重复校验退避)须区分网络中断、格式与规格、同批未结项、失租和到期。受控 `RM-FAULT-TRANSPORT-028` 核实原件连续两次时长不符、接管、排期间隔计算和同单恢复，不能证明真实队列唤醒时间或供应商账单。

R06、R07 的混合解冻收尾按原请求逐项核实。诊断缺失时仍按受理事实阻止重提，迟到已完成只修正原单判断。见[无库单测](../tests/test_direct_collection_diagnostics.py)，仅覆盖收尾投影，不能证明真实供应商状态、账单及并发接管。

tests/check_cancel_inflight.py 的两项期满检查复核原错误、公开回执与解冻后无重复提交。tests/check_direct_network.py 注入网关收到或未转发时断开及强杀。tests/check_direct_occupancy.py 和 check_credit_expiry.py 验证占用、冻结分别到期。tests/test_direct_pool_limits.py、test_direct_storage.py、test_direct_outputs.py 核验并发边界、超时、取消、磁盘与续租隔离及进程回收。见[恢复矩阵](../deploy/providers/direct-dispatch.md)。隔离验证不能代替真实账单与容量验收。

[读取参考图](../deploy/providers/direct-reference.md)时中断，未记录意图可重验同一原件，已有意图只按原请求恢复，无需重读附件。临时读失败不发单，到期由独立扫描释放。明确无原请求且输入失效时按不可交付释放，保留受控原因及原目标。

## 确认回执与积分视图

同一轮、同一范围和价格重复请求沿用原报价和过期时间。消费确认后丢失回执按当前租约和原批准编号找回任务，不再依赖原文件可读。只有未消费授权才重验文件、模型、定价和当前余额。浏览器读账超时不得发起任何写入。见[恢复矩阵](../deploy/providers/direct-director.md)。

## 直连生成的方案写回

归档临时失败只重试原方案写回。版本已变化或次数耗尽时以 plan_update=unavailable 保留附件，禁止重复生成、重复计费或改写新版本。

## 会话附件的私有存储

收到 attachment_direct_required 时刷新工作台并重新选取原文件，禁止自动换通路重发。[上传](../deploy/ATTACHMENT_UPLOAD.md)断线、取消或回执异常时停止自动发送并核对原对话。未登记对象可按平台保留策略处理，不能直接删除按摘要共享的内容。

### 视频审核后再次确认

VIDEO-MODERATION-004 对照原批准、换路由版本的新批准、实质修改后的新批准。只有中间一笔命中既有拒绝，提交数为零且全额解冻。原请求查询优先。未知、仅有文本或其他任务号不能登记审核拒绝。复核 FAULT-TRANSPORT-043 的嵌套身份冲突和 FAULT-VISIBILITY-062 的空表迁移。

R05、R08 的工作区写回异常按[原对象核对](../deploy/BOSS_WORKSPACE.md)处理。一次 PUT 后缺回执只能在原期限下读同一原对象，无法验证则不重发，保留主失败与附加发布失败。专项 `RM-BOSS-WORKSPACE-001` 仅验证已写入后丢回执的恢复，损坏、缺失和取消另有离线故障测试。

## 检索与解析的回执竞争

S07、S08、S15 在失租、释放或重复回执时不得重开原任务。按[隔离专项](../deploy/V6_SQL_REVIEW.md#发现模型的任务锁与回执)核对活动写、过期追加与后续重复回执，保留首份结果和原过期原因。并发测试允许任一成功写者先到，要求后续写入不能覆盖。该专项不调用外部模型。
