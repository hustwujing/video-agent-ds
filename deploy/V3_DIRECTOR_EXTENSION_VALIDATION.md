# V3 分布式导演扩展真机验证

> 2026-12-14 更新：直接脚本执行链路已按用户要求移除；本文保留历史证据，当前执行协议见 [沙箱 Agent 唯一路径](SANDBOX_AGENT_ONLY.md)。

日期：2026-12-12。基线运行代码：`1f084df4106b386cb69e7eff5650e3c23eaad327`。三条 Case 均为无 Mock 真链路，测试账号、对话、素材引用和任务在结束后软删除并完成清理。

| Case | 实际链路 | 结果 |
| --- | --- | --- |
| `RM-V3-DIRECTOR-NATIVE-001` | HTTP API → DSH → Milvus/MySQL catalog | 通过；「华强买瓜」返回现成 V3 方案摘要，后台媒体任务为 0，没有误发 `reference_discover`。 |
| `RM-V3-DIRECTOR-QC-001` | 精确素材包 → DSH → `extract_qc` → edit Worker → BOSS → media callback → DSH checkpoint | 通过；唯一媒体任务为 `extract_qc`，没有 `agent_edit`；产出 1 张联系表，原会话回排并给出总结。 |
| `RM-V3-EXACT-AUDIT-001` | 精确蓝图／角色版本 → video_read → qwen3.8-flash decision rubric → media callback | 通过；`engine_errors=0`，合法角色参考图未被路径门禁拒绝；准备、查看、推理、整理四阶段各出现一次，没有第二轮完整 VLM 循环。 |
| `RM-V3-DIRECTOR-EDIT-001` | DSH → `run_edit_script` → edit_script 媒体任务 → 隔离沙箱 → media callback → DSH checkpoint | 验证专用剪辑工具不再空参数调用 CLI，也不会误退化到通用 `agent_edit`；完成后回到原会话总结。 |

第三条首次执行时，业务断言已经通过，但测试脚本在 media callback 尚未结束时删除测试会话，触发“导演投影仍 running”的清理保护。根因是测试等待条件只等媒体 job 终态，没有等待自动回排的 DSH turn。修复后 Case 同时等待媒体终态和对话所有 turn 终态，再执行清理；从干净前置条件重跑通过。该修改不影响前两条已通过 Case：第一条没有媒体回排，第二条原本已经等待完整对话空闲。

该清理异常还暴露出一个跨域隔离问题：Indexer 的 leader 顺带执行有界会话清理，清理异常原本会被当成 Milvus 索引失败，把已经校验有效的 collection 状态改成 `error`。现改为会话／登录清理独立记录 `material.housekeeping.failed` 并在后续周期重试，不污染素材检索可用性；若索引状态此前因这类异常进入 `error`，下一周期立即校验 collection 数量和摘要，校验通过后恢复 `ready`。单元测试覆盖清理失败隔离、立即复核和 `error → ready` 恢复。

专用剪辑 Case 首次执行还发现两个适配缺口：DSH 已正确提交 `edit_script`，但模型把 `edit_kit.report` 错写成字符串／关键字参数，任务正常失败；失败回执轮次随后又自动提交了第二个新任务。现已在导演契约明确 `edit_kit.report({"summary":"..."})` 的对象参数，并把 `edit_script` 与通用沙箱统一纳入失败回执重提门禁：终态失败后只能向用户说明，只有后续用户消息明确授权才能新建任务。

当前 manifest 因此从 181 条扩为 185 条：原有 61 条、新增 124 条；`end_to_end_no_mock` 从 35 条增为 39 条。

最终在 `61fb1309269bb438adb70cf87a0783e54b526b91` 运行 `--affected v3_extension`：4/4 通过，failed/skipped/not_run 均为 0。生产消息过滤只读取工具的结构化纠错／受理状态，不匹配任何用户、模板、会话或中文错误文案。

## 直连版本的镜头夹具

抽帧、精确参考审片和委派沙箱的测试共用固定模板。原片取自已固定的素材版本。第 3 镜使用一份内容一致、路径独立的 MP4 测试样本，按当前版本记录约定选择第一版。测试标识仅在自有测试会话中绑定该文件，模型与路线均显式标为 fixture。没有生成请求、供应商回执或积分流水。这组用例不能证明供应商实际出片。

发布工作区前核对源文件、独立文件、快照的大小和摘要。只允许原镜头、无已有版本、目标文件不存在的首次准备。准备结果未确认时保留种子日志，不重新执行。沿用原有会话围栏和清理，不修改生产取片规则。原任务已失败时仍需等导演回执完成后再回收测试会话。

沙箱委派可能先交付文字回执，稍后才释放分配。测试使用原会话的轮询一起读取 phase，直到任务无运行项且均已离开 cleanup、导演已结束，连续两次确认才验收。沿用原总期限、每秒一次、媒体 5 行和导演 65 行的越界哨兵，SQL 仍以 ix_media_conversation 取原会话。超时或清理失败时保留原原因和测试身份，不重复删除或再次委派。生产队列和租约不变。
