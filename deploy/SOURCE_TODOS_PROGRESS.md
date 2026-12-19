# 源进度到小白持久事件：设计与复核

固定源 a2c51887 的 storyboard_director._default_llm_invoker 请求 SSE，编剧复用
同一调用；video-analyzer-runner 监听实际子进程的 [PROGRESS]，研究 analyze.py
输出 reference_analyze/media/asr/decompose 阶段，发现输出 search/covers/images 等。
源的本机 listeners/session 文件不成为小白线上权威。

## 承载和不变量

- 编剧／分镜继续在原导演 Worker 内，由 storyboard_transport 的一次原请求、
  ChatStream 与 child_progress.Progress 上报；原操作 revision/lease/request_id
  及父 input 围栏约束事件。模型正文和私有推理不进入进度。
- 每次输出阶段首次进度使用原操作 SELECT 中的数据库时间作为 phase_started_at；
  原事件持久化该起点，后续采样复用。界面以子 task/revision/stage 识别，恢复最近
  历史也从原起点计时。无额外 SQL、状态表或计时写入；本地值仅是展示采样状态。
- 解析／发现继续在原 Media Worker 对应队列运行。shared.business.run_cli 读取
  原受限子进程 stderr，将有限阶段交给原 media.progress，使用 job.progress/SSE
  和既有历史恢复。没有新 Agent、进程池、服务、队列、轮询或模型请求。
- 新 ReferenceProgress 仅在一次 CLI 调用内保留有限阶段序号与失败标志；只接受
  reference-discover/image-search/reference-analyze/video-analysis-query 的已知阶段。
  不相信子进程传来的 job/turn、百分比、文本、完成或授权字段。补齐遗漏的
  reference_analyze，公开文案全部由宿主固定映射。
- searching→collecting→analyzing 单向推进；重复和回退在 SQL 前丢弃，每次 CLI
  最多三次原进度事务。进度失败后该调用停止尝试观测，不重试业务、不更改终态；
  原 check/总期限负责取消和失租终止。原 media.progress 仍复核父对话、job lease、
  running/cancelled，并保持原事件与工作流写入、提交后通知。没有新增 SQL 查询。
- 原 CLI stdout/stderr 总字节和行上限继续有效。本地标志只是减载，不能授权发布；
  进程恢复仍由原 SQL 状态和 lease 决定。最终完成来自原结果验收与任务完成事务，
  不能从子进程 progress 的 completed 推断。

## 恢复与验证计划

| 输入／故障 | 必须结果 |
| --- | --- |
| 实际子进程重复阶段洪峰／阶段回退 | 至多三次 SQL 进度，阶段不倒退 |
| 上传视频 reference_analyze | 原任务收到 reference_analyzing |
| 非法 JSON／数组／未知阶段／非研究命令 | 不写事件，不影响业务 |
| 伪造 job/turn、文案、完成或私有推理 | 只采用宿主身份与固定文案，任务仍在运行 |
| 原租约更换／取消／终态后迟到 | 原 SQL 围栏拒绝，不追加可见进度 |
| 进度写入失败 | 本次 CLI 不再尝试进度，不重发模型／供应商请求 |
| SSE 分块／无终帧／超时／取消 | 原请求账本保持准确事实，不因断流换协议重发 |
| 同文案新子任务／修订、刷新只保留最近采样 | 新阶段独立计时，刷新恢复数据库起点 |

实际子进程、SQL/Redis、套接字及原工具链回归结果后补；该设计不构成十万到达
容量证明或上线验收。完整源／目标矩阵与统一发布仍按总计划执行。

## 已有组件证据（未部署）

- reference-child-progress-final.log：28/28，11.015 秒。实际子进程 1000 条重复阶段
  只进入三次原 SQL 进度，SQL/Redis 验证上传阶段、取消与旧租约；实际套接字验证
  分块、总期限、取消、EOF、完成但截断及单响应 JSON；原 CLI 环境和进程回收通过。
  显式注入的一次进度存储异常被断言，不进行第二次观测或业务重试。
- 首轮相同组 28 项中 25 项通过，三项旧环境夹具没有新增解析冻结范围，在实际
  发送前被拒绝。夹具补齐原 _analysis/effective_settings，并断言子进程采用冻结
  模型；没有绕过生产范围校验、删除失败测试或放宽模型请求身份。
- progress-original-tool-paths.log：25/25，47.608 秒。编剧和分镜真实 Tools→原
  操作账本→进度回调→SQL 事件→原结果路径验证；重复请求不再发模型或进度。
  模型明确受控注入；另含解析 Worker 原响应归档/恢复和源研究工具回归。
- progress-actual-upload-cli-final.log：1/1，2.217 秒。真实 FFmpeg 生成自有短片，
  原资产受理→Media 领取→Execution.prepare→受限 CLI→stderr→原 job.progress
  完整接线通过；模型账本无请求。首轮测试查询误用了不存在的表名，修正为原
  discovery_model_attempts；运行链路未为测试放宽。

上述证据未覆盖真实外部模型、完整浏览器重连、十万同时到达或生产部署；这些仍是
统一总验收门槛，不能将组件用例数相加冒充 84 专项或 10 个无 Mock E2E。

## 子操作阶段计时复查

真实 Chromium 首轮复现新 revision 因相同文案继承旧时钟。修复后
child-progress-browser-final.log 通过：同阶段不重置、新修订／新任务独立计时，
历史只保留最近一次采样仍恢复原起点，解析／搜索固定文案和终态后迟到事件正确。
这是受控 HTTP 的浏览器契约，10 次读取、0 写入／模型／SQL，不冒充线上重连。
原图片／供应商进度浏览器回归通过（child-progress-vision-regression.log）。

child-progress-phase-clock.log：18/18，37.726 秒。真实隔离 SQL 验证同子操作多次
采样起点一致、原请求替换与取消围栏、失败不提交起点；编剧／分镜原 Tools 路径
和重放不增加模型请求通过。SQL 仍为原 task/revision 点查，只多取数据库时间；
32 条／步骤与原间隔预算未扩大。规范检查、JS 语法和 diff 检查通过；尚未发布。
