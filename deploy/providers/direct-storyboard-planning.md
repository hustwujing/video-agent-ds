# 分镜创作与视频售卖

## 设计与恢复矩阵

| 场景 | 依据及结果 | 失败与恢复 |
| --- | --- | --- |
| 新分镜、视频分析推荐 | 主导演在原 turn 租约下读取会话视频设置。已售只传原模型及原供应商对应的可售组合，未售保留原模型的创作边界，说明仅供创作。分析只取推荐时长。 | 只对路线未开放做创作处理。损坏的快照、非法身份、协议错误继续拒绝，禁止自动改模型或供应商。 |
| 已回复、已保存、下架或服务重启 | 既有分镜步骤、原始请求、任务修订、输入与回执均走原账本。按分镜输入中冻结的时长验证新结果，老输入沿用原有约束。 | 过期租约、取消或迟到响应继续使用原围栏。未知受理状态不重发，不重新联系视频供应商。 |
| 用户要求下单 | 先明示计划所需规格与可售组合的差异，改方案需用户确认。报价按当前精确供应商和原计划复验，冻结、消费、派发和原单恢复协议保持不变。 | 不可售、规格不符均拒绝报价。创作边界不授予支付权限，不替换参考图、时长、画幅或声音。 |
| 角色图片卡 | 先逐个读取精确版本的角色详情，再复用对应默认或指定造型的完整令牌。 | 发现结果不授权使用。角色未绑定、令牌不匹配、原件缺失或不可读继续拒绝，不能模糊匹配、静默换角或自动确认。 |

## 部署与验收

影响导演 Worker、分镜协议子进程及视频分析任务入队的推荐参数。使用既有 SQL、租约、存储和预算，无新表、索引、服务或配置。新逻辑仅投影已加载的有界规格和当前角色详情，无额外网络请求、逐镜查表或并发任务。检查在途任务后部署同版本业务包，更新所有导演 Worker 并核对进程加载版本。回退保留原工作区和分镜输入，不重放消息或人工重发模型请求。

离线检查覆盖可售与不可售、原供应商停用、快照损坏、在途下架、入参约束、精确角色及造型令牌。真实 Director 仍须用原分镜和复杂角色方案 Case 验证原模型请求、每一对工具回执及唯一编译结果，失败后纠错不抵消原失败。

开发阶段已在隔离环境执行上述边界的离线单测，覆盖分镜协议、原图卡片、视频解析、交接和直连报价。运行方式为在仓库根目录以项目 Python 环境执行以下命令。

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=.:tests:experiments/video-agent XIAOBAI_LIBRARY_SYNC_ENABLED=0 \
python -m unittest tests.test_storyboard_planning tests.test_direct_channel tests.test_v6_storyboard_protocol tests.test_storyboard_injection_contract tests.test_video_analysis_handoff tests.test_video_analysis_preparation tests.test_video_analysis_protocol tests.test_generation_settings tests.test_script_handoff tests.test_direct_offers tests.test_direct_story
```

此项检查未进行真实推理或提交付费任务，不能替代原真机 Case 的复验。
