# V3 分布式导演扩展真机验证

日期：2026-12-12。基线运行代码：`1f084df4106b386cb69e7eff5650e3c23eaad327`。三条 Case 均为无 Mock 真链路，测试账号、对话、素材引用和任务在结束后软删除并完成清理。

| Case | 实际链路 | 结果 |
| --- | --- | --- |
| `RM-V3-DIRECTOR-NATIVE-001` | HTTP API → DSH → Milvus/MySQL catalog | 通过；「华强买瓜」返回现成 V3 方案摘要，后台媒体任务为 0，没有误发 `reference_discover`。 |
| `RM-V3-DIRECTOR-QC-001` | 精确素材包 → DSH → `extract_qc` → edit Worker → BOSS → media callback → DSH checkpoint | 通过；唯一媒体任务为 `extract_qc`，没有 `agent_edit`；产出 1 张联系表，原会话回排并给出总结。 |
| `RM-V3-EXACT-AUDIT-001` | 精确蓝图／角色版本 → video_read → qwen3.8-flash decision rubric → media callback | 通过；`engine_errors=0`，合法角色参考图未被路径门禁拒绝；准备、查看、推理、整理四阶段各出现一次，没有第二轮完整 VLM 循环。 |

第三条首次执行时，业务断言已经通过，但测试脚本在 media callback 尚未结束时删除测试会话，触发“导演投影仍 running”的清理保护。根因是测试等待条件只等媒体 job 终态，没有等待自动回排的 DSH turn。修复后 Case 同时等待媒体终态和对话所有 turn 终态，再执行清理；从干净前置条件重跑通过。该修改不影响前两条已通过 Case：第一条没有媒体回排，第二条原本已经等待完整对话空闲。

当前 manifest 因此从 181 条扩为 184 条：原有 61 条、新增 123 条；`end_to_end_no_mock` 从 35 条增为 38 条。
