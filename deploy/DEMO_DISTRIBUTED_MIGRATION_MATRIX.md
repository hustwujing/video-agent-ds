# ai-tool Demo → 小白分布式实现矩阵

源规格：`experiment/video-agent-20261211@744439a9693f28f090b7d88bc9bbdfa88a6d4bc3`
小白迁移基线：`fd16e48eb4c14c21c87db4eab0d4eaa7000fdbd4`

本表是发布门禁。`完成` 必须同时具备小白承载点、分布式副作用语义和测试；源 GUI／Extension 文件存在不算实现。

| Demo 产品能力 | 源实现目的 | 小白承载与迁移决策 | 分布式关键点 | 状态 |
| --- | --- | --- | --- | --- |
| V3 蓝图、正交画面层、世界与角色策略 | 提升模板组合、换角与改场稳定性 | 严格 V3 素材包、核心编译器、DSH 拍摄规则 | MySQL 精确版本+BOSS 包；任务固定版本 | 完成，线上付费真机通过 |
| 角色声音库存与原生对白 | 有干声精确绑定，无干声仍可自然开口 | 角色检索能力、分镜编译、DSH 提示和生成参数 | 精确 audio_id；不伪造 TTS；无声同场角色不绑音频 | 完成，部署前回归通过 |
| Catalog 搜索／详情／预设 | 选模板、角色、风格和剪辑方案 | DSH 工具→Milvus 召回→MySQL 精确描述符 | Milvus 非权威；绑定后 X/Y 不漂移 | 完成 |
| 模板导入／升级 | 把外部模板变成可拍 V3 | 素材馆上传、严格校验、离线 V2→V3 迁移 | 上传权限、不可变版本、软删除、BOSS | 完成，revision 166 迁移通过 |
| 小白独有素材馆承载面 | 源 Demo 无此页面，但所有模板／角色／预设协议最终都从这里入库、检索和分发 | V3 上传说明与示例包、严格错误提示、能力检索；详情展示正交画面层、角色模式、场景重构、对白／声音能力和逐服务同步状态 | MySQL 版本／权限权威，BOSS 不可变包，Milvus 派生检索；列表和详情分别分页 | 完成，线上 Chromium、9/9 服务同步与 2/2 Indexer 通过 |
| 用户素材上传／列表／删除 | 为角色、原片、音频提供创作输入 | API 直传 BOSS、assets、`asset_list`、现有删除协议 | 对话归属、SHA/size、分页、软删除/引用 | 完成 |
| 联网参考发现与候选确认 | 找热梗、角色设定和公开视频参考 | 迁为受鉴权异步媒体任务；候选通过事件卡展示，分析前保留用户确认 | 网络访问在 Worker；结果进 BOSS/workspace；MySQL 候选状态、超时、取消 | 完成，部署前回归通过 |
| 参考视频分析／拆镜 | 用户确认后解析原片并形成结构化拍法 | 异步媒体任务调用共享 Vision；支持已确认候选和当前对话视频附件，结果交给 `plan_init(research_ref_id)` | 用户确认权威在 MySQL；不在 DSH 进程长阻塞 | 完成，部署前回归通过 |
| 方案创建、修改、批量原子调整 | 形成可恢复的结构化拍摄计划 | DSH 工具调用 core CLI，workspace 快照回 BOSS | conversation lease、tool receipt、workspace CAS、精确素材 refs | 完成，部署前回归通过 |
| 剧本未填充门禁 | 防止模板占位文字直接拍摄 | 从 Extension 前置判断迁到 `request_approval` 服务端校验 | 不能只靠提示词；审批前读取当前精确计划与镜头范围 | 完成 |
| 阶段确认 PLAN/SMOKE/BATCH/POST | 试拍与付费批拍前让用户确认 | approvals、确认卡、媒体准入 | 确认 ID、计划版本、范围、失效与引用释放 | 完成，部署前回归通过 |
| UpDream 项目创建与隔离 | 每个创作项目不串画布和素材 | generation Worker 使用 `run_id` 稳定项目名；创建前精确名称对账，失败则停止生成 | 崩溃后查回原项目；未知状态不落到全局默认项目 | 完成，部署前故障回归通过 |
| 参考素材上传到 UpDream | 把本地/BOSS 素材转为生成可引用 asset ID | 生成 Worker 预处理；远端名包含 64-bit 内容哈希，回执丢失时分页查回 | Worker 换机可复用；查询页数配置化；无法唯一确认则停止 | 完成，部署前故障回归通过 |
| 生图／生视频提交 | 执行付费生成 | `_submit_media`→`provider_attempts`→UpDream CLI | 全局限额、稳定幂等键、未知回执、迟到回执、恢复 | 完成，部署前故障回归通过 |
| 任务续查与结果下载 | 超时后续办原任务，避免重复扣费 | provider 账本轮询；core 重取 URL 和原子下载 | accepted/completed 只查原 task_id；下载失败不重提 | 完成，源回归通过 |
| 多版本 Take 与选择回退 | 返修不覆盖较好旧版本 | run state takes + BOSS workspace | generation receipts 防重复；选择是工作区 CAS | 完成，部署前回归通过 |
| Style frame／QC sheet | 从原片锁画风，生成质检拼图 | 短媒体任务写 BOSS 工作区，DSH 工具只提交任务 | 不阻塞导演；结果可跨 Worker；路径不出授权视图 | 完成，部署前回归通过 |
| VideoRead 技术+内容+对白验收 | 黑帧、冻结、声音、画面、口型和台词验收 | media job + FFmpeg + `shared.vision` qwen3.8-flash；Decision rubric 也走共享网关 | 统一超时、进度、凭证、重试；不读取工作站钥匙串或直连 Google | 完成，部署前回归通过 |
| 单镜返修与有限自动重试 | 质量问题精确修复且不重复副作用 | V3 `qc_repair`、provider 状态矩阵、同任务续办 | 参数错误可改参；unknown 不重提；默认有限 5 次 | 完成，部署前回归通过 |
| 后期合成与字幕／音效 | 六种剪辑预设和最终成片 | edit Worker/core post assemble；POST 也需结构化确认 | 租约、BOSS 快照、用户友好进度、FFmpeg 结构化错误 | 完成，部署前回归通过 |
| 自定义脚本剪辑 | 复杂剪辑由 Agent 编写和修复脚本 | 小白阿里云隔离沙箱；保留源 edit context/Take/产物注册意图 | allocation 账本、无公网、超时强回收、交付校验 | 完成，部署前回归通过 |
| 生成／剪辑状态与取消 | 用户随时查看、取消后台任务 | job events/SSE、`job_status`、API cancel、导演 `cancel_job` | 取消 fencing、上游不可取消时继续对账回收 | 完成，部署前回归通过 |
| 导演模型列表与按会话切换 | Demo 可在空闲时选择 4 个导演模型 | **不引入**；用户已明确确认上线模型必须固定。小白使用必填 `XIAOBAI_DSH_MODEL`，全部同类型 Worker/Harness 相同 | 不产生按模型分池、checkpoint 跨模型或调度容量分裂 | 用户确认不迁移 |
| 会话历史、恢复与多会话 | 切换项目后继续上下文 | conversations、checkpoint BOSS、共享 Harness 生命周期 | session lease、关闭单会话不关进程、进程挂掉拉起 | 已有 |
| Extension 上下文图片裁剪 | 防历史图片撑爆上下文并保持顺序 | 小白不把原始图片字节注入导演历史；`read_file` 只返回有界识别文本，图片批次显式编号 | 有界内存，不丢当前用户附件，不泄露图片／推理正文日志 | 完成 |
| GUI 进度、确认、预览、Range 与安全路径 | 用户理解长任务并安全查看媒体 | 小白前端+SSE+API media response | 鉴权、子路径、Range、增量卡片、前后台立即刷新 | 完成，线上 Chromium 与真实媒体通过 |

最终报告会把每个“待”更新为代码位置、测试 Case、部署证据或经用户确认的明确决策。
