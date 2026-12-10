# 服务交接与本地状态审查

本轮从确认卡估价失败扩展检查 API、导演、媒体、素材、沙箱、模型网关和 Redis 的交接。复现基线为 `59b7fd1`；使用已发布代码快照叠加本轮补丁验证，排除同时进行中的未提交数据库改造。没有按会话 ID 特判，也没有扩大整个素材缓存目录的 Landlock 权限。

## 已复现并修复

| 问题 | 触发与影响 | 修复及验证 |
| --- | --- | --- |
| 进程缓存路径写入持久状态 | loader resolve 素材链接后得到 `process-*/packages/item/version-sha`；旧归档只替换仓库根，保留了进程身份。换 Worker 后确认卡 dry-run 的 ffprobe 返回 Permission denied；旧缓存回收后也可能缺文件。 | 保存为 `{template-repository}/templates/...`；读取按当前视图的 item/version/SHA 精确重定位。原存量地址也按同一身份解析，不访问原 Worker 缓存。原方案实际 dry-run 已通过 1 图／1 视频预处理。 |
| 素材预览／下载只按 slug 查找 | blueprint 与 character 可以合法使用同 slug，旧读取可能选到另一种素材。 | 同时匹配逻辑目录对应的 kind；CID 路径读取已绑定版本，无 CID 读取对应类型的当前版本。多解明确拒绝。真实 MySQL 与文件句柄回归。 |
| 视图同名链接覆盖 | 两份不同素材／版本映射同一逻辑路径时，存在后写覆盖或静默保留第一份的可能；并发下更明显。 | 原子创建 symlink，已存在时核验精确目标。不同目标明确 material_path_conflict，释放本次 FD，不覆盖已有绑定。并发双线程回归验证。 |
| 沙箱输入把合法链接当越界 | `material_file` resolve 后要求结果仍在 view 目录内；合法包实际位于该视图明确绑定的缓存目录，所以 inputs 被拒绝或 edit_context 丢失可传引用。 | 只允许 view 自身文件或它明确绑定的包内文件；绝对路径、`..`、包内逃逸链接仍拒绝。输入与 context 传输回归。 |
| 迟到供应商受理回执被租约拒绝 | 原请求已提交，原 Worker 失租约后获得 task_id；旧 remember 要求当前 job lease，导致原编号不能登记，恢复者只看到 submitting/unknown。 | accepted 回执按原 job/request_key 行登记，校验 task_id 一致性与状态单调性；不回退终态、不覆盖最终账单字段。终态更新与任务推进继续要求当前 lease。真实 SQL 阴性对照与修复回归。 |

## 其余交接点逐项核对

| 交接点 | 检查结论与证据 |
| --- | --- |
| API → 导演：受理、取消、重复请求 | MySQL 持久任务、唯一 dedupe 与事务计数；原 request_id 重试。同 CID 串行、账号／全局限制和墓碑复活由 25 项隔离队列回归覆盖。 |
| 导演 → 媒体：计划、审批、引用 | workspace 版本与审批 scope 在领域事务校验；媒体任务保存 owner/root lineage，引用从 turn 交接。工作区归档、恢复统一通过本轮路径 codec，交接不保存本地 view 身份。 |
| 多 Worker／重启后的素材 X/Y | 相同 item/version/SHA 才能恢复；不在视图中的版本明确 material_reference_unbound，不换到新版本。覆盖旧缓存删除、目录地址和 JSON 分块边界。 |
| 缓存借用 → GC | 已有 entry/usage 锁、SH 文件句柄和 inode 核对；API 响应持句柄至结束，任务视图持至操作结束。原 cache/GC 单测继续通过，本轮不改变 GC 或删除 BOSS 原件。 |
| 沙箱分配 → 接管 → 清理 | 持久 allocation token、原 attempt 绑定、lease/revision/execution fence；未知创建不直接重建。复核原实现及准备恢复单测，本轮不把它替换为本地 PID 权威。 |
| 沙箱事件／交付 → 宿主 | 事件序号与 SQL cursor 原子提交，重复事件跳过；回执比对 execution/revision，最终更新仍 fence。task_inputs 的合法包路径问题已修复。 |
| 模型预留 → 跨修订结算 | 授权绑定当前 execution；预算属同一 job，旧合法请求只结算原预留。没有为此重新授权旧执行，相关安全单测保留。 |
| 生成恢复／取消 → 供应商 | 使用原 request_key/task_id，不重提 accepted/unknown；完成回执按 task_id 去重，已完成兄弟项不重复记账。迟到受理缺口已修复，其他状态保留 lease fence。 |
| Redis 唤醒／缓存 → MySQL | 通知仅在 commit 后发布，失败有 SQL 兜底；活动缓存有版本与过期边界。3 项历史／唤醒 SQL 回归及独立三节点 Redis Cluster 清空验证通过，不操作托管 Redis。 |
| Harness 会话 → checkpoint → 新进程 | 实际原生 Harness 配本地模型替身验证：4 会话共用 PID、工具路由隔离、取消保留兄弟会话、checkpoint 恢复及 supervisor 重启通过。 |
| 共享配置／本地预算 → 全局占用 | 本地份额统一向下取整，SQL 管全局额度；本地 token/PID 不分配业务余数。本轮无实例专属配置。 |

## 范围与验证

- 新增 `tests/test_material_path_portability.py`：路径、API 表示、文件授权、版本、流式边界、并发冲突与确定性失败抑制。
- 新增 `tests/check_distributed_handoffs.py`：5 项真实 MySQL 回归；只创建／删除自身隔离库，DDL 固定在已提交版本，不受工作区改表中间态影响。
- 普通单测、25 项队列回归、原生 Harness 本地替身、3 项历史／唤醒及独立 Redis Cluster 均在隔离基线上验证。当前用户方案只做本地 dry-run，不提交付费生成。
- 修改共享路径代码后，API、导演、生成和剪辑都需要更新代码并重启；保留原会话与方案，恢复确认卡后仍由用户在界面确认。

本次是服务交接审查与故障注入，不代表任意网络分区／多主机文件系统组合都已压测。供应商无 task_id 的未知提交仍需按原记录核对，不因保存迟到回执而自动重提或复活终态任务；本机维护锁的单主机边界保持原有约束。

最终隔离验证：94 项普通单测（其中 14 项路径／授权用例）、25 项队列回归、5 项真实 SQL 交接回归、3 项历史／唤醒回归、原生 Harness 本地替身和独立三节点 Redis Cluster 检查通过。CID 长期保留引用仍沿用完整列表读取，版本元信息按 500 条批次处理；这是引用规模成本边界，不能将其表述成整个读取路径只检查 500 行。
