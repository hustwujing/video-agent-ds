# 统一 Media Worker 开发约束

本文件适用于 `edit-worker/`，该目录承载统一 Media Worker，覆盖图片、视频、编辑和素材发现任务。先读[根约束](../AGENTS.md)与[统一规范](../docs/CODING_STANDARDS.md)，重点参考[任务状态机](../docs/standards/04-task-queue.md)、[外部副作用](../docs/standards/05-external-effects.md)、[存储](../docs/standards/10-storage-materials.md)。

## 职责与入口

- [main.py](main.py) 为统一媒体服务入口，见[部署单元](../deploy/updream-video-ds-media-worker.service)。[scheduler.py](scheduler.py) 为图片、视频、编辑、素材发现分别建立调度器、新执行池与续办池；每类线程预算独立配置。单类领取阻塞不能串行阻塞其他类别；清理独立执行。
- [aliyun.py](aliyun.py) 管沙箱分配与回收；[agent_job.py](agent_job.py) 管 Harness 执行；[shared/media.py](../shared/media.py) 是媒体状态协议；[直连执行](../shared/direct_execution.py)记录原请求与回执，[对账入口](../shared/media_reconciliation.py)按能力查询原单。[provider.py](../shared/provider.py)只供会话删除检查未决请求。
- 新提交、观察远端任务和清理使用各自池及预算；等待远端的 running 任务仍计入账号占用。
- 只保留一个媒体启动入口和一套调度实现；禁止恢复旧角色启动开关或独立生成／检索 service。退役名称仅用于停写迁移、防止误启动及历史发布证据。

## 必守协议

- 每个媒体任务独立维护优先活动成员；执行／续办／清理接管立即更新，有效心跳续期。需要物理清理的终态保留标记至清理完成，只删除自身；快速失败重试不能漏续期。
- 自定义处理仅执行 agent_edit；直接脚本执行器已移除。旧 edit_script 记录仅保留历史及原身份清理，不重提、不转换为付费 Agent 任务。
- 每次领取、更新、取消、完成均校验 lease；Agent 编辑还要校验 revision/execution。产物、事件、workspace 和引用在原完成事务提交。
- 远程创建前持久化 allocation attempt/token，查询与清理绑定原身份。旧返回只登记原 attempt，不能挂到新尝试。
- 未知分配保留容量；清理失败持久退避。准备超时仅在未开始 execution、原尝试已安全处理后允许有限重试。
- 生成 accepted/unknown 只能查询原请求；已完成但回收失败只重试回收。同一 provider task_id 的交付去重，估算 credits 不称为实际账单。
- 宿主独立核验输入、receipt 和交付文件；缺少素材或验收未通过不能伪装成功。取消保留已经取得的有效产物。
- 只准备当前任务需要的文件；临时数据位于数据盘，不能清理其他任务目录或 BOSS 原件。

## 验证与排障

- 使用[隔离队列回归](../tests/run_mysql_queue_checks.py)、[准备恢复](../tests/test_sandbox_recovery.py)、[生成回执](../tests/test_generation_receipts.py)、[任务契约](../tests/test_task_contract.py)、[专项故障回归](../tests/check_remaining_db_risks.py)。
- 云沙箱／生成的真实联调有外部副作用；先用 SDK 替身和独立 SQL 验证调用次数、迟到结果、取消与回收，再做受控联调。
- 排障按 job→phase/lease→attempt/execution→provider receipt→产物串联；卡在 cleanup 与仍在业务执行分开判断，禁止为释放名额盲目重提。

- 素材发现只执行 image_search/reference_discover；独立队列、执行与模型在途预算，搜索等待不能占剪辑线程。准备和 CLI 共用原 started_at 的期限，失租/取消回收子进程组；未决模型账本只接受原请求回执，不自动重放。用户授权的未决期限释放只改本地占位为 expired_unknown，保留未知账单和原身份，不退款、不重新执行父任务。
- 外部对账使用独立线程池，按 CLUSTER_EXTERNAL_RECONCILE_SLOTS / MEDIA_WORKER_COUNT 向下均分；份额为零不运行。查询和清理不占生成／剪辑执行池；每次单行领取、原身份回执和审计，不成为第二套媒体任务调度器。

- 沙箱同一分配身份仅首次创建；未知重入只查询。清理有独立 SQL token、总墙钟、单页上限与持久释放期限；expired_unknown 仅释放本地占位，禁止自动准备恢复。所有迟到结果保留原身份，不重开终态。见 [专项部署说明](../deploy/SANDBOX_RECONCILIATION.md)。
