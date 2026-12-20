# 源 TODOs → 小白逐能力复核与全量真机报告

## 2026-12-20 全量结果

本轮清单共 **1,398 项**，保留原 1,048 项，新增 350 项。执行 1,397 项，严格通过 **1,395 项**，未决 0 项。两项外部检索在真实浏览器上验证了用户可见的原因、可用结果和下一步，保留原严格失败。另有一项 B 站原片链路因 HTTP 412 按约定未执行。各项限制见 R158。已推送分支并部署，未合并主分支。

| 测试类别 | 清单 | 严格通过 | 仅用户反馈通过 | 未执行 |
| --- | ---: | ---: | ---: | ---: |
| 无 Mock 端到端 | 75 | 72 | 2 | 1 |
| 真实依赖 | 184 | 184 | 0 | 0 |
| 真实依赖与故障注入 | 1,098 | 1,098 | 0 | 0 |
| 浏览器契约 | 39 | 39 | 0 | 0 |
| 隔离容量 | 2 | 2 | 0 | 0 |

[全量逐项结果](SOURCE_TODOS_FULL_RESULTS.tsv)和[历次批次](SOURCE_TODOS_FULL_ATTEMPTS.tsv)按唯一 ID 关联，列出每次执行的提交和证据摘要。结果跨 56 个执行版本，最后一次正式判定为准。补充的用户反馈检查不增加数量。线上业务完成但外层报错时，表中 business_passed 照录外层值，内层原始结果见 R158。

[本次追源专项](SOURCE_TODOS_ACCEPTANCE.md)对应 84 组场景、383 个唯一 ID，其中新增 350、复用 33。全量表再次逐一核验，383 项全部严格通过，其中 10 项为无 Mock 端到端。追源专项属于全量子集。各项架构落点及限制见下表，部署和配置复核见 R160。

## 当前源与小白逐项对照

源提交 `a2c5188`，小白适配基线 `da121b8`，静态复核见 R89，后续变动见 R92 起。
[文件落点](SOURCE_TODOS_LANDING.tsv)列出源文件和目标路径，[函数表](SOURCE_TODOS_FUNCTIONS.tsv)
定位拆分函数。表中编号对应[84 个专项](SOURCE_TODOS_CASES.md)，R 编号为本报告的
逐项检查及修复。各项执行版本见[分批验收记录](SOURCE_TODOS_ACCEPTANCE.md)。
源本机状态由小白现有服务接管。编剧、分镜在 DSH，视频解析在 Media Worker 的
editing 类。原云沙箱继续单独处理自定义剪辑。未增加常驻子 Agent 服务。

| 编号及源能力 | 小白实际执行与恢复 | 验证依据和仍受限制的结论 |
| --- | --- | --- |
| M01 编剧、澄清与修稿 | DSH 的 `scriptwriter.py` 调用共享任务和版本账本。改稿绑定原稿，前端可增删台词、更换说话人和表达方式 | 01–16、R11、R19、R27、R52。线上纯剧本、局部改稿、转拍通过，结构编辑另有受控验证 |
| M02 分镜与编译 | DSH 的 `storyboard.py` 交接准确版本。编译器复查动作、对白、时长和画幅 | 03、17–24、R28、R60、R72。首次转拍失败已保留，修复后复验通过 |
| M03 确认与权限 | API 卡片经 `script_confirmation.py` 复核原确认和人物。变更失效，付费图片、视频和合片逐次授权 | 17–28、R20、R80–83。独立定妆在 R94 复验通过，合片和重启各自通过 |
| M04 视频解析、追问和精查 | `video_analysis_job.py` 恢复原媒体任务和已归档字节，按原步骤取回结果 | 29–40、R37–42、R51、R56、R73–76。上传的三条线上路径通过，外部选片受 HTTP 412 阻断，源项目同机复核见 R97 |
| M05 受控并行 | `media.py` 仅让授权的解析和发现任务并行，`media_workspace.py` 按写集和原版本合并 | 75–82、R24、R53。隔离 SQL 验证双 Worker、冲突、取消、迟到和回滚 |
| M06 模型、角色设置和提示词 | API 管理员控制默认与允许集，用户设置按所有者隔离，任务冻结有效版本和摘要 | 41–48、71–74、R09、R12、R26。四项产品开关与原任务恢复分别核对 |
| M07 流式进度 | `agent_stream.py` 和 `child_progress.py` 汇入原事件与 SSE，按任务和修订区分进度，终态从账本读 | 62–64、84、[进度报告](SOURCE_TODOS_PROGRESS.md)。断线不推断外部调用已取消 |
| M08 导演工作记忆 | DSH 在导演轮次及模型调用前读取已提交引用，有变化才读取正文。上下文末尾临时注入不超过 8 KiB | R01–06、R22、[触发与权限](SOURCE_TODOS_CONTEXT.md)。提示不代替授权 |
| M09 编排、研究与执行 | 源拆分函数分别进入原 core 编译、工具和任务宿主，用户输入、画风、人物和镜头引用逐层校验 | R30–46、R48–49、R60、R62、R67、R89。394 项为三个目录的静态对照，不能折算为真机数量 |
| M10 定妆、依赖和拍摄 | 仍由 Media Worker 领取和续办。执行器在已有并发上限内让已写回新图的后继补位，外部请求靠原身份续查 | 25–28、R47、R55、R57–59、R71、R78–83。受控验证返修、取消和停发。真实 V7 拍摄及重启验证各一次提交 |
| M11 混合检索与索引 | Indexer 每七天全量，先取基线，切换后追增删改并持久化公共水位。增量复用冻结编码器，旧集合按宽限卸载 | 49–56、R07、R23、R64–65、R76。[分块 LSA 及有限词表](SOURCE_TODOS_SEARCH.md)存在近似，旧集合卸载与删除分开统计 |
| M12 素材与模板 | 原素材馆提供筛选、预览、选取和准确版本。源仓移走的原包继续从存储按摘要取回 | R08、R10、R21、R86–88、[素材核验](SOURCE_TODOS_MATERIALS.md)。包个数与索引文档数分开统计 |
| M13 后期、字幕与交付 | 原 Media Worker 按独立合片批准读取原 Take，复查音轨、时长和最终成片 | 27、R17、R25、R46、R81–83。线上全片解码和静音样本验证仅覆盖相应素材 |
| M14 用户界面 | 原前端接入剧本分页、人物确认、设置、选图、重报价和历史恢复，由 Nginx 独立发布 | 16、57–61、R11、R13–16、R68。受控浏览器与真实线上调用分开计数 |
| M15 生命周期与内存 | 会话删除消费者、对象盘点、进程与临时文件清理保留原回复和未决身份，拒绝失租发布 | R24、R57、R64、R66、R84–88、[资源回查](MEMORY_LIFECYCLE.md)。短程回收和到达压力无法证明长时间无内存增长 |
| M16 迁移、部署与回归 | 先备份、空库恢复和转换，核对实际服务、前端和原状态。分批验收后再判断能否进入全量 | 65–70、83–84、R69–71、[迁移](SOURCE_TODOS_MIGRATION.md)及[容量](SOURCE_TODOS_CAPACITY.md)。383 项追源用例在全量中严格通过。另有三条外部链路限制见 R158 |

## 2026-12-20 首次付费专项前的阶段结论（后续见 R77 起）

当时运行代码 `a209bab`，已部署到小白，未合并主分支。定妆图仍由 Media Worker
领取、暂停和续办，单次执行内按已写回的新图补位。详见 R47、R55、R59、R71 和 R76。
[源文件落点](SOURCE_TODOS_LANDING.tsv)覆盖 110 个主要文件，
[函数对照](SOURCE_TODOS_FUNCTIONS.tsv)列出 394 项。逐项差异以正文和实际验收为准。

- 与基线逐 ID 比对，1048 个原 ID 保留，新增 347 个，另有 33 个旧 ID 纳入追源复核。
  [380 项清单](SOURCE_TODOS_ACCEPTANCE.md)列出执行版本和批次，分批去重后有 370 项
  受控或隔离、6 项线上无 Mock 通过。[原定 84 个专项](SOURCE_TODOS_CASES.md)
  中有 83 项在这份清单内，十万到达另列在[容量报告](SOURCE_TODOS_CAPACITY.md)。
- 定妆图、定妆图转视频、交付、执行中重启恢复 4 项尚缺累计 Updream credits 上限。
  以上未发起，不能用受控回执代替。另有旧失败与证据缺口见 R74–R76。
  暂未进入 1395 项全量回归，未完成最终放行。
- `a209bab` 部署后 `post-vision` 124 项全部通过，含 12 项定妆图依赖和 5 项取消。
  其中 94 项属于追源范围，另外 30 项为历史检索与审片，分开统计。过程检查包括
  原始租约、原任务号、失败后的提交次数和返修输入，受控供应商没有发生真实扣费。

## 版本和范围

| 对象 | 固定版本／状态 |
| --- | --- |
| 上次源适配基线 | `80c7105c79b6a9b68cd95278413183d276d0e36d` |
| 本次固定源 | `a2c51887bbfd1aecf17d42100077a1f0f34c444e` |
| 小白实施基线 | `da121b8c93c8a13d678ffaf10956a3518238a913` |
| 目标 | GitHub 分支 `feat/source-todos-20261219`，版本及生产复核见 R71 起各节 |
| 部署验证 | 已部署并完成约定范围的全量测试，检索限制见 R158，未合并主分支 |

2026-12-19 以源仓库两固定提交的 `git diff --name-status --no-renames -z` 重新核对
**整个仓库**，共 1232 个唯一路径：71 修改、134 新增、1027 删除。
[完整路径清单](SOURCE_TODOS_SOURCE_FILES.tsv)包含变化类型及 M 编号归属，仅表示
检查范围，**任何一行都不自动表示语义复核通过**。路径使用 NUL 分隔输出解析，避免
中文路径被 Git 的引号／八进制转义误认为另一文件。

原私有规划清单是 1230 项：缺根目录 `.gitignore` 和 `README.md`，并把中文
`experiments/video-agent/视频创作Agent逆向需求与分布式合并规格书.md` 保留成转义路径。
现已补入两项、纠正路径，保留原已规划 110 个主要变化文件的能力归属。不能仅按
`experiments/video-agent/` 路径过滤：它只有 896 项，会漏掉根文档及 334 个
`templates/` 变化。

主要代码范围为 core 64、Pi 12、GUI 25、prompts 9，共 110 项；另外包含源测试
57 项、实验／评测 33 项、overlays 2 项、依赖和启动脚本、模板校验、素材及文档。
删除条目不代表授权删除线上原件、历史版本、模板或会话引用；分别核查导入、版本
读取、恢复和数据保留。固定源的文件清单也不是功能全集：从变化入口继续追踪其
依赖的未改文件、提示词与工具协议，不能只看新增函数。

## 复核方法与结论口径

每个源入口／能力拆出独立行为，记录：

1. 源文件和函数、输入输出、配置与默认值、触发时机、使用时机。
2. 小白承载服务、具体文件和函数；从用户／导演入口一直到消费者、存储、事件及
   返回界面的实际调用链，禁止以“存在同名模块”代替接线证明。
3. 权威数据、owner／conversation／revision／lease／attempt、授权、账本、限额、
   取消及恢复；检查退出、重复、迟到、超时、重试、回滚和多实例，不只看成功路径。
4. 源对应测试与小白实际测试 selector、运行环境、结果和完整证据；区分单测、
   受控模型／HTTP、真实 SQL／存储／Milvus、真实云端到端及线上验收。
5. 行为差异、缺口、修复和再验结论。已有等价能力可复用，但必须给出证据；
   架构不同不是自动免除功能的依据，其他工具“可查询”不等于源自动提醒已保留。

同时从目标反查所有新增／改动模块、配置、SQL、提示词、迁移和前端，识别无入口
代码、无消费者配置、未更新的旧调用方、权限或额度旁路及未覆盖的恢复路径。
关闭功能时已受理任务仍须可查询、取消和恢复，不能只验证开关开启。

状态只使用“已验证的具体行为”“已有等价复用且有证据”“已确认的架构适配”或
“阻断／待核查”。一个能力的部分行为通过，不得给整项标完成。所有缺证据项
保留；不把通过的用例数相加当作 84 个专项或 10 个无 Mock 端到端的完成数。

## 已逐点核对的行为与发现

下表源路径除特别说明外相对 `experiments/video-agent/`，版本均为上表固定源。
目标链接相对本仓库。证据描述限定在已执行的范围；后续目标改动后须复核影响。

| 编号／源行为 | 小白实际落点与调用链 | 已有证据／差异 | 当前结论 |
| --- | --- | --- | --- |
| R01：`pi-extension/index.ts` 的 context hook 每次模型上下文调用 `createWorkingMemoryCache.buildCompactWorkingMemoryForActiveRun`；引用不变复用，变化重读 | [main.py](../dsh-worker/main.py) 首次 `context_restore`，以后 [model_trace.py](../dsh-worker/model_trace.py) Relay → `Pool.context_memory` → `Tools.context_memory` → [Memory.refresh](../dsh-worker/working_memory.py) → [snapshot](../shared/director_context.py) | SQL 已提交 active_run／对象引用替代源本地 stat；下载在 SQL 连接外，不覆盖未发布 CLI 草稿。11 项真实隔离 SQL／本地存储子进程／受控 HTTP 测试覆盖首次、重启、变更、缓存、回滚和切换 | 该刷新行为已验证；新增每步查询的容量验收未完成，不能据此放行整个 M08 |
| R02：`applyTailWorkingMemory` 仅末尾临时注入，assistant prefill 不改写 | [working_memory.py](../dsh-worker/working_memory.py) `append_tail`、Relay 原请求指纹 | 新增 assistant prefill 不追加用户消息回归；7 项摘要单测、17 项真实 SQL/HTTP 专项和原生 Harness checkpoint/重启验证通过 | 注入行为已对齐；全量上下文压缩/容量验收仍待完成 |
| R03：`formatPendingGatesTail` 提示目录角色、参考图／视频和定妆审看 | 新增 `director_context.snapshot` 同快照读取 SQL 活动卡和 pending 搜索组，`format_tasks` 每步注入 | 目录角色已接入实际点击、准确素材版本/变体、编剧和计划发布校验及每步有界提示；60 项关联回归通过，后续 17 项边界与 1 项删除通过，实际 CLI 发现并修复 char: 直传差异；设计图版本投影、实际点击/自然语言确认、视频首次受理守卫及每步提示已实现，135项回归134通过、1项旧夹具修正后相关21项通过；逐项回查撤销了误加的“全体旧角色补来源”门槛，改为本次采用与实际编译造型校验；同时修复上传误分类、冷 Worker 缺原图、旧造型同名图片恢复错误，43项实际 SQL/CLI/存储专项通过，详见角色确认契约；全链路/容量验收仍未完成 | **部分实现，仍阻断完整待确认事项等价结论** |
| R04：`formatScriptWriterTail` 提示准确版本、待 reply、纯剧本转拍、确认后下一步 | `director_context_state` 持久当前任务指针；`director_context` 两条唯一键读，`Memory.refresh` 从准确 session_ref 恢复模式，`format_tasks` 自动注入 | 无 active_run 恢复、准确版本、缓存、重建及损坏拒绝已验证；新增创建/get/确认切换、立项清空、回滚保留和迟到不抢指针，44 项领域回归与 11 项边界专项通过 | 显式当前任务语义已实现并验证；完整 M08 与线上容量验收仍未通过 |
| R05：`formatVideoAnalyzerTail` 与 activeJobs | `director_context` 对最多 64 个解析单批读取原媒体状态；自动附加段优先在途/unknown，保留当前任务和研究版本 | queued/running/completed/unknown/cancelled 变化、旧在途优先、原生恢复通过；实际点击未派发投影、跨轮次校验和首次受理不重发已实现，含停写历史回填与 ready 门槛；71 项关联回归中 69 项通过，2 项旧夹具缺少归档协议，修正后相关 4 项均通过；input-required已补冻结澄清、无模型的原结果恢复、get/每步提示/界面；24项含实际CLI路径专项通过，归档恢复追加验证见解析契约；复查发现直接 URL 被误登记为强制搜索待选，已补 available 状态与受限历史转换；实际卡片跨轮确认和原媒体续办验证通过，详见上下文契约 | 已修复本行已定位的提示／衔接缺口；整个解析链路的真实供应商与容量验收仍未完成 |
| R06：`formatWorkingMemoryCompact/inspectRunAuthDomain` 展示当前授权及 phaseOverride | shared/director_permissions 从 SQL 确认单读取待确认／批准／失效／消费摘要；DSH 每次模型请求前刷新实际媒体业务阶段 | 单次四个有界索引范围；方案引用不变仍刷新；41 项关联回归通过，真实 scope 格式和缓存／阶段补充 5 项通过；已消费保留原 job，明确区别于源的可复用授权 | **组件实现及回归通过；真实流程与容量验收待完成** |
| R07：`core/catalog.py` 加权词法、概念、LSA 及混合排名 | 原 API／导演 → [catalog_service.search](../shared/catalog_service.py) → [material_search.candidates](../shared/material_search.py)；Indexer 训练 [catalog_training](../shared/catalog_training.py) 并冻结 collection 编码器；[Results.search](../shared/catalog_results.py) 有界重排 | 9 项真实隔离 Milvus 专项通过；5340 文档、15 查询，11 个非空查询首位一致、4 个空结果一致，源前五合计 28 个结果保留 27 个，部分次序不同。源 full SVD 改为有界流式近似，不声称排序完全相同 | 主链路和该样本质量已验证；已补冷加载并发/失败退避/准确换版及真实训练超时、失租取消、父进程死亡回收；最大配置合成词频训练峰值91192 KiB，仍需完整服务资源对照、容量与索引发布故障验收 |
| R08：源空查询返回 `_slots_summary`，便于区分主演／道具／环境槽位 | `catalog_service.add_slots` 对最终页按准确素材版本批读白名单槽位；不改变 Milvus 文档 hash | 6 项真实 SQL（追加缺省/null 槽位回归）、15 项编码/API 单测、1 项真实 Milvus→浏览链路通过；旧版/新版不混用，字段及字节预算、唯一键访问有证据 | 缺失槽位已修复；统一容量及线上验收待执行 |
| R09：源 `gui/public/js/ops-drawer.js` 的角色设置入口迁到小白，反查新增目标草稿行为 | [agent-settings.js](../frontend/agent-settings.js) 按固定五角色保存 owner／conversation 草稿集合，切换和重新读取前持久保存；原版本与未决请求随角色恢复 | 已修复切换丢稿。真实 Chromium／受控 HTTP 验证三角色切换与刷新、原请求重试、CAS、跨 owner、管理员权限撤销、存储失败前阻止写入、合计 2 MiB UTF-8 上限、不重建活动输入；日志 `settings-role-browser.log` PASS | 此草稿缺口已修复并通过浏览器契约验证；整套设置能力及线上验收仍未完成 |
| R10：源根 `.gitignore`、`README.md` 及根 `templates/` 的清洁克隆／素材退出 Git | 小白保留 SQL 素材版本与对象原件；`templates/scripts/validate_templates.py` 补无本地包的共享配置校验，中央索引仍由原 MySQL／Milvus 承载 | 干净克隆实际 CLI 4/4、严格逐包回归 6/6，通过且无跳过，详见[素材复核](SOURCE_TODOS_MATERIALS.md)；根 README 的模型默认、稳定工具前缀、自动后期仍分别核对 M06／M08／M13；源自动 post 与已批准的小白独立 post 确认须在最终差异表说明 | 干净克隆行为已补齐验证；各行为及数据保留的最终验收待完成 |
| R11：源 `render-gates.js` 的 `renderScriptScenes`/`renderScript` 支持台词结构与文案编辑 | `frontend/interactions.js` 编辑器→原卡响应→`script_confirmation.validate_writer_edits`→DSH `interaction_edit`→core `edit_screenplay`→未确认新版本；长稿由 `script_pages` 冻结、API按页读取 | 此前只改词是能力缺失，现补增删、说话人/表达方式、标题/方向/亮点；同时回查补上普通方案卡亮点入口。纯协议31项、实际SQL/CLI/对象/存储故障20项及Chromium专项通过；模型与HTTP明确受控，源/目标具体证据见[长稿与编辑](SOURCE_TODOS_SCRIPT_PAGES.md) | 该缺口已补实现并完成专项回归；M01/M03/M14整项与容量/线上验收仍不能记为完成 |
| R12：源 `prompt_registry._catalog/read_prompt_settings/save_prompt_settings` 支持四个只读内置编剧 Profile 与另存 | 原设置 API→`agent_settings` 准确 builtin/sha256→编剧任务冻结→core `script_writer.initialize`；前端选择／预览／另存沿原版本与回执 | 发现只迁文件未接选择入口，现已补齐。24项设置回归、后续26项 SQL／实际 CLI／对象与纯协议回归、Chromium选择／刷新／另存通过，详见[内置创作偏好](SOURCE_TODOS_PROFILES.md)；模型／浏览器 HTTP 明确受控 | 该入口缺口已补实现并验证；完整 M06、容量与线上验收仍待闭合 |
| R13：源 `ref_compiler._apply_design_settings`、`registry.handle_image_settings_patch`、`route_policy.build_design_route_params` 与 GUI `renderSettings` | core `design_settings`→原 DSH plan／workspace CAS／scope→原 Studio API 与确认卡；dry-run 和实际执行共用冻结路由参数 | 补齐逐图规格、纯背景、旧待生成稿规范化、图片卡修改与重新报价；实际 SQL／CLI／API 五项和 Chromium 一项完成逐例过程验收，原故障记录保留；见[图片设置契约](SOURCE_TODOS_DESIGN_SETTINGS.md) | 该缺口已实现并专项验证；Take 输入历史已落地见 R14；完整视频规格入口及 M09/M10/M14 全链路仍待继续实现和验收 |
| R14：源 `execution/design_stage`／`recovery.archive_design_take` 和视频 Take 保存当次实际输入 | 原 provider receipt 引用不可变输入对象 → core 恢复／归档 → 原工作区视图与历史预览；详见[Take 输入](SOURCE_TODOS_TAKE_INPUTS.md) | 已补上传前后原身份复核、冻结参数文件、冷恢复原模型／正文、旧缺失不伪造、去重保留缺失、软删除盘点。九项隔离 SQL／对象／实际 executor、七项原存储专项和 Chromium 一项完成过程验收；原供应商十项、取消接管四项回归通过 | 已补累计正文入口、批次预留和原任务恢复。37 项本地与 49 项隔离回归通过。待核对存量规模与集群负载 |
| R15 源 `drawers.js/renderSettings` 与 `protocol.js/buildSettingsPatch` 的视频设置 | Studio 原报价卡 → DSH 原确认范围 → 原编译器 budget 与 shot_refs → 新剧本确认或同范围重新报价 | 图片与视频设置 12 项 SQL／CLI、2 项 Chromium 通过，含混合值、缺失引用阻断、刷新、断网复用原请求和零生成提交 | 入口已接入，真实供应商能力和线上卡片待验 |
| R16 源 execution 与 recovery 的旧 Take、产物下载和失败修复 | 原 Media → core.executor 收集和原子合并，shared.provider 与 external_reconciliation 匹配同一任务号，原队列和 SQL 权威不变 | 旧工作区中断后回收、404、下载截断、额度下调、任务号冲突、兄弟回收和重复操作详见[恢复矩阵](SOURCE_TODOS_TAKE_INPUTS.md) | 生成链路统一验收 80/80 和对账等 34 项回归通过。真实付费链路另验 |
| R17 源 orchestration/timing、shot_compiler、post_assemble、video_read 的多句台词和语音时间窗 | 原编译和修订阶段通过 core/subtitle_timing 按镜头保存每句，Media 后期复用拍摄质检与 FFmpeg，审批及工作区发布事务不变 | 时序单测 10 项，真实合片 8 项，L0 技术质检 5 项，独立本地 ASR 17 项。真实合片使用受控语音时间输入，语音模型另测，仍需实际成片验收 | 本地合片与 ASR 分项已验证 |
| R18 小白新增状态的迁移、原请求恢复与发布保护 | scripts/migrate_source_todos 与原 MySQL 维护锁、备份和恢复流程 | 隔离库迁移 12 项通过，含拒绝漂移、旧回执与完整备份回灌。未操作线上库 | 隔离恢复已验证 |
| R19 源 `script_writer.send_script_writer_a2a_message`、`load_script_artifact` 的建稿、修订和读旧稿 | DSH `Tools.call` 调用 `scriptwriter.Runtime` 与原 CLI，`shared.scriptwriters` 在对话租约内锁定版本并关联模型请求与对象回执 | 9 项生命周期、7 项工具路径通过。重复调用、存储失败恢复、并发竞争与局部编辑均核对真实 SQL 记录和请求数。云模型响应受控 | 编剧事务已验证 |
| R20 源 `script_confirmation.confirm_script_session`、`script_handoff.inherit_confirmation` 的原稿确认与分镜继承 | `Tools.ask_user` 与 `interactions.respond` 绑定卡片，编辑由宿主续办，DSH 分镜读取 `handoff_snapshot`，计划发布事务执行 `script_confirmation.inherit` | 6 项确认与 4 项交接通过。重复回执唯一，过时卡、交接中改稿和新视觉内容无法继承旧授权。未创建付费审批。分镜与编剧上游响应受控 | 交接协议已验证 |
| R21 素材候选选用与定妆预览 | DSH 工具读取已授权候选，角色变体与别名沿原采用事务写入。预览与费用审批各自校验 | 15 项通过，核对选用结果、预览字节与审批边界 | 工具与采用事务已验证 |
| R22 导演上下文恢复与权限 | 共享中继按本次已校验路由归属拒绝事件，模型账本约束原请求，工作记忆在宿主恢复 | 25 项通过，包含重复请求不重发、恢复失败发送次数为零。模型上游受控 | 权限与中继恢复已验证 |
| R23 素材编码与干净环境 | 进程内限额、失败退避，训练进程由索引父进程监管，模板加载不依赖开发机文件 | 5 项缓存并发与 8 项训练进程、模板检查通过，未覆盖云端模型 | 限额和本地退出已验证 |
| R24 子任务事件与工作区 | 沿现有子任务流和工作区快照执行，限制传输与恢复体积 | 14 项通过，真实本地套接字和文件，跨实例线上重连须另验 | 本地流和快照边界已验证 |
| R25 源 core/sandbox_kit/edit_kit.py 的字形、按宽换行、居中、多行圆角底 | 原 Media 的 agent_edit 下发 edit_kit 与 remote_worker，读取实际字体首个字面，用 FFmpeg 测字及渲染 | 11 项子进程验收通过，实际加载模块、工具次数、输出次数、PNG 像素和音轨均核验。使用逐字符宽度，字距和换行可能与源 Pillow 有像素差异 | 本地能力已验证，新包的云端能力和实际任务待验 |
| R26 源 Profile 个人偏好、会话覆盖和全局设置 | 原 API 登录校验，shared.agent_settings 与 SQL 回执 | 17 项逐一核对 HTTP 方法、状态、受理身份及提交记录，覆盖并发写、跨账号、损坏对象和开关关闭 | 隔离库、实际 HTTP 路由与本地对象已验证 |
| R27 源整稿读取、长稿修订与历史查看 | DSH 编剧与确认、API 按原 gate 读取冻结页、会话删除及对象盘点 | 3 项通过。损坏页保留 503、原卡、版本与重试提示。改稿重放只落原回执，删除不再发布 | 原稿、归档和交接已验证，模型响应受控 |
| R28 历史分镜和媒体状态适配 | 离线 convert_storyboard_settings 与 convert_media_workspace，写前预检和原请求核对 | 10 项核对每次实际转换数、旧请求身份，重复执行为零，未知请求、错误基线、上传中断受保护 | 隔离迁移已验证 |
| R29 源 research/analyze._slice_local_window、http_utils.download_external_video_stream 与 bilibili.fetch_bilibili_dash_stream | Media 原任务 → reference-analyze 准备 → core.web_research、media_crawler.capture_video_window → 原不可变对象和任务结果 | 6 项分别验证实际画面和音轨、按原片时间记录、DASH 双流、失败无残留及澄清。HTTP、模型和语音结果受控 | 本地截取已验证，线上真实来源与模型待验 |
| R30 源视频拆解、参考检索和任务独立续办 | 原 media.submit / claim / finish、discovery_models.reserve、video_analysis 与 media_workspace | 25 项核对实际队列、模型槽位、归档和版本。并行任务同路径冲突、租约替换、回滚及未决请求不重发 | 隔离 SQL 通过，真实远程双任务待验 |
| R31 源进度与子进程退出 | shared.child_progress、dsh-worker/runtime_streams | 5 项高频事件和迟到拒绝，4 项原生管道回收，4 次原生退出 FD 均回到 5 | 实际管道与 SQL 通过 |
| R32 源上传引用和模板槽位 | DSH plan_uploads.selected / hydrate、catalog_service.add_slots | 8 项上传校验、取消、超时、损坏与清理，6 项核对 SQL 精确版本、索引及读正文前的字节预算 | 隔离传输与 SQL 通过 |
| R33 源角色、定妆和参考确认 | interactions.create / respond、design_reviews.user_input、generation_scope.sync、media.submit 和三类离线回填 | 13 项角色、19 项定妆、16 项参考。核对提交、实际回执、续办轮次和任务身份，含重复点击、旧确认、并发选择和失租 | 隔离 SQL 与 Redis 通过，未产生付费请求 |

`strict-batch3-acceptance.json` 36 项通过，覆盖前轮 32 项及新增 4 项。最初遗漏了历史页的真实
确认动作、损坏对象日志和 POST 校验请求，逐项修正路径及故障声明后完成复验。
`window-repro.log` 复现两条外链路径按整秒合并缓存、同名上传片段互相覆盖。
首版修复对缺片抛错，二次核对发现源会要求补片，改为小白原 input-required 协议。
旧清单保留了初版异常预期，明确改成验证澄清内容、无视频产物、无拼图替代与清理，
保留上传越界的异常断言。`analysis-sweep-r5.log` 另有 47 项关联回归通过。
隔离回归 r4 在本轮视频改动前完成 145 模块 1140 项，未跳过。


复验 `todos-stage2-acceptance.json` 的 272 项中 144 项通过，29 项待审，99 项未获执行证据。
本轮未通过的 128 项都缺完整过程和路径，后续分别补证并重跑。R25 独立报告
`kit-strict-3-acceptance.json` 不计入上述 272 项。沙箱准入首次缺可用 Harness，
第二次缺模型配置，隔离环境启用 deepseek 并指定 controlled 后与工具包共 22 项通过。
该轮未提交云端请求，随后改动换行测量并增加第 11 个工具包用例，复验 23 项通过。

R19 至 R24 统一复验记录 `todos-strict-batch2-acceptance.json` 共 93 项通过，包含此前 26 项。
第一轮 271 项仅 50 项通过，48 项待审、173 项未执行。发现 7 个文件缺直接执行入口，
涉及 67 项。已补入口并在清单生成时检查，首次补跑有 62 项虽在 unittest 成功，
仍缺逐项过程或路径证据。补全真实调用观察、拒绝次数和归属后按批复验。
首轮上下文复验另有两条失败事件无法归属，修复共享中继后已复验。
此前隔离回归 r3 的 145 模块、1140 项无跳过，时间早于本轮中继和证据变更，须重跑。

R19、R20 私有记录为 `writer-combined-r1-acceptance.json`，共 26 项。初次采集遗漏
非法输入触发的两次初始化，且无分镜时空查询返回元组造成采集错误。已修正对应
次数与空集处理，验证成功、失败、迟到及重放，逐项匹配错误阶段与次数。

R17 私有记录为 `post-bound-r1.log`、`post-timing-r4-acceptance.json` 和
`post-timing-asr.log`。逐项检查字幕的原拍摄版本、变速、静音尾段、手工偏移、
多说话人、独立标题、删镜头／重排以及跳过后恢复。真实合片每次校验原素材摘要、
输出所在工作区、字幕文件、烧录路径与唯一新增发布记录。中文样本做了首中尾
短语覆盖，人工逐字和时间精度仍需验收。

R18 的 `migration-r2-acceptance.json` 按方法核对过程与工具路径。
十万到达对照、API 内存差异及试验范围见[压测记录](SOURCE_TODOS_CAPACITY.md)。

R01 的 11 项 selector 位于 [check_working_memory_restore.py](../tests/check_working_memory_restore.py)，
包括取消、失租、跨输入拒绝、并发只下载一次、EXPLAIN 点查及刷新失败时无模型意图／
上游请求。日志 `context-refresh-final-sql.log`：11/11，4.989 秒；
`context-refresh-native.log`：原生四会话及恢复 PASS；
`context-refresh-unit.log`：23/23；`context-refresh-storage-plan.log`：9/9。
初次取消谓词错误的失败记录仍保留，修正为 `IS NULL` 后的通过不覆盖首次失败。
这些日志均保存在私有 `.data/source-review/`，不提交账号、原始用户数据或运行日志。
受控模型与本地存储不冒充真实云模型／BOSS 端到端。

R07 的 `catalog-milvus-final.log`：9/9，106.091 秒；
`catalog-milvus-quality.json` 记录上述样本质量和差异。离线近似模型比较、真实
Milvus 比较及十万用户到达是三个不同层次，不能用其中一个替代其他。

### R30–R33 的复验记录

首次统一验收中媒体业务断言通过，但故障声明和两条失败事件信息不完整。
补齐发布冲突、归档缺失、原请求失败与进度写入的结构化诊断，冲突不会将未知请求改成已完成。
确认卡首次对账将夹具预置的在途任务误计为新任务，改用原始 job_id 做差集，
把再次检索也纳入核对。模板测试首次收集时导入缩进错误，修复后重新生成清单。
分组原始记录为 media-strict-2、progress-strict-1、runtime-strict-1、upload-strict-1、
slot-strict-2、decision-strict-2 的 acceptance 报告，合计 96 项。重复复验不累计。
统一复验 todos-stage3-acceptance.json 共 276 项通过，失败、未运行、待复核均为零。
原请求状态标签补充后 media-recheck-3 再验 41 项通过。unit-batch-r5 隔离运行
145 个模块共 1144 项，无跳过。各组存在重叠，不将结果叠加为不同场景。
此时逐函数复核仍发现适配差异，后续画风与外部角色定妆修改须另行验收。

### R34–R36 画风、定妆和试拍逐项复核

| 源实现 | 小白落点及架构约束 | 已验证行为 |
|---|---|---|
| R34 orchestration/domain 的正向风格提取、plan_free_create._match_style_id 和 cast_resolver 的角色重命名 | core/orchestrator 使用同一视图的 loader.load_style_presets 和已有分镜、剧本交接。world_adapt 保留未改的选择，并同步名字和引用 | 否定、转为目标画风、混搭和自定义要求、样片与角色冲突。测试素材包改名后更改台词、切换造型和预处理保留原声，内置 NPC 另验 |
| R35 auth._recompute_summary、world_design_patches.handle_world_adapt_patch 与源执行前检查 | orchestrator.character_requirements 供摘要、executor 报价和逐批执行共用。沿用 WaveControl 和 SQL 原任务回收，不引入新调度器 | 直接角色与场景区分、封面、319/320 像素、部分绑定和已停用定妆、两个独立选择、旧批次只查询原号 |
| R36 storyboard_director 和 plan_free_create._select_free_create_hero_shot | 原分镜宿主及 free_create 编译器共用链根规则，显式指定保留前序约束 | 独立第二镜和接力第二镜分别选中第二镜、第一镜，分镜与直接构建结果一致 |

专项 adapt-strict-5 通过 9 项。使用实际计划文件、FFmpeg 和隔离 SQL，供应商返回受控。
最初测试缺少图像库，改用 FFmpeg。统一验收先后发现采集属性冲突、缺少冻结生成设置、
停用用例修改了旧计划对象，均已修正并复验。源 test_prompt_contracts.py 直接套在小白
上仅通过 5/13，另有素材视图、前端宿主和解析超时路径差异。不能把直接复跑计作通过，
需要分别用原生素材版本、交互和外部请求防重协议验收。

新增测试使用自有角色包、WAV 和 PNG。首次夹具用了错误的对白入参，纠正后复现
声音指令双重替换和切换造型后图片所有者回到素材包名称。改为仅替换一次并沿用当前角色名。
普通字幕按小白既有规则仅保留说出的内容，带有说话人前缀的旧稿单独同步前缀。

todos-stage4 首次 284/285，取消与流式 EOF 竞争时，原请求已写为未知，但上层将取消误判为
普通断流。shared/storyboard_transport 在缺少终帧时复查父任务取消，分别断言取消和普通
断流的异常类型，未放宽故障数量。adapt-strict-7 复验 10 项角色与 5 项真实 HTTP 套接字，
style-regression-4 复验 103 项，均通过。todos-stage5 统一复验 43 组共 286 项全部通过，
未运行和待复核均为零。这些数字不代表真实云端生成或发布验收。

### R37–R39 参考视频解析逐项复核

| 源实现 | 小白落点及架构约束 | 本轮证据 |
|---|---|---|
| R37 research/analyze._build_decomposition_prompt、_build_segment_keyframe_grid | video_analysis_job.Execution.run 经原 CLI 控制文件传入精查关注点，web_research 逐段直接抽帧。旧任务保留原请求输入 | 43 秒双色原片取第 2 至 42 秒，两组六格颜色正确，两个模型输入同时包含精查关注点和个人要求 |
| R38 _merge_segment_decompositions、_normalize_analysis_output | Media 原归档和 video_analysis_facts.project。保留所有时段摘要、去重叙事、场景布局和混合声音信息。实际时间码独立校验 | 4 段只保留 2 镜仍有全部摘要。双色测试还原原片第 2、22 秒，非法时间拒绝并保留已完成事实 |
| R39 _recommend_merged_segments | shared.video_analysis.bind 在原租约事务中按 video 角色冻结推荐上下限，和分析模型、用户授权分别处理 | 隔离 SQL 核对 paiwo-v7 的 3 至 60 秒范围，单测核对旧任务、两种上限、首镜和接力关系 |

grid-strict-2 统一验收 23 项通过，analysis-migration-2 复验 37 项通过。两组重叠。
真实 FFmpeg、隔离 SQL 和存储子进程，模型回复受控。源超长视频特定条件可分六段，
当前沿用小白四次模型请求上限，全时轴均分。源超时后改短提示词重试在原请求结果
未知时不安全，小白继续按原身份对账。更长样片的细节密度、真实模型和精查续办
仍需在 M04 验证。详见[解析发布核查](SOURCE_TODOS_ANALYSIS.md)。

关联组 grid-assoc-1 首轮漏加 dsh-worker 导入路径，1 项未能导入 tools。
补齐路径后 grid-assoc-2 和独立 Redis 的 grid-assoc-3 均通过 100 项业务断言。
后者 33 条 priority.cache_update_failed 均来自显式清空 Redis URL 的
DiscoveryQueue.setUp 及复用该夹具的模型、交互和令牌用例，分布为 1、1、30、1。
这组只能证明数据库降级路径的业务结果，不能作为缓存正常写入的证据。

### R40–R42 外部参考与角色检索复核

| 源行为 | 小白执行位置与边界 | 复查结果 |
| --- | --- | --- |
| R40 `research/discover` 区分资料、教程、原片与角色 | Media 的 `web_research.discover_reference` 调用本地 `research/discover`，使用原词、标题和来源证据。独立保留排序依据，不改 WBI 回执 | 初次缺少本地规则，后续曾误丢原片标题匹配。最终 11 项源行为回放通过，原 HTTP 412 降级保留原始详情 |
| R41 `research/webpage` 百科主图与图库、角色归属 | `media_crawler` 通过限定的公开 API 提取图片。预取、直链、封面、回退和补图走 `image_search` 的角色过滤，最终地址在写入前再校验。成组人物分别登记。SQL 的 `research_selection.discover_groups` 仅投影实际图片候选 | 百科 3 项通过。新增 `CharacterDiscovery.test_competing_names_are_filtered_before_registration_and_card` 追到图片缓存与选择组，未匹配角色没有下载记录，未产生视频确认 |
| R42 `image_search` 多来源排序、过滤、补图 | DSH 工具和共享校验经 Media 原命令进入 core。排除词独立传递，引用校验不放宽。来源多样性在排序、快筛和补图后复核，可信主图免筛，图库按需快筛，定向补查一次，沿用 `discovery_models.invoke` | 单次拼图、连续拒绝终止、无重复下载、缓存内容、重定向排除、失租与取消边界见 `test_character_discovery`、`test_v4_image_search`、`test_v6_search_migration` 与原队列测试 |

源 `test_image_search_and_site_routing` 共 28 项。直接套用时，源夹具依赖本项目没有的
网关密钥函数。离线补上禁止直发的占位函数后，最初 14 项通过，修复后 23 项通过。
余下 5 项逐个核对，适配回放共通过 28 项，不能将两次结果相加。

- 26 项保留源断言。对源夹具没有实现的第二图片搜索主机提供空的成功响应，
  对原始图像模型调用用测试桥接到源夹具的响应，保留图像编号、内容、任务类别、
  超时和调用次数校验。没有在业务实现中新增直连网关。
- 2 项分别用小白同名测试验证。404 必须返回 search_incomplete 和可追踪的受控提示。
  去重后不足一页时不自动续查，next_page 为空，仍允许用户主动发起新的检索。
- 初次统一验收中测试提供的 WBI 元数据返回 404，业务断言通过但过程验收失败。
  补齐隔离的正常元数据后通过，另用真实本地 HTTP 连接独立验证异常诊断。
  最新 5 项过程验收、81 项检索回归和 100 项关联回归均通过，存在重叠。
  关联组仍有前述主动关闭 Redis 的 33 条降级告警。阶段性 44 套 290 项过程验收
  已通过，部分用例启动后又增加了排除词、候选边界和取消检查，受影响路径已重跑。
  发布前仍须在同一候选版本复跑。以上没有验证公网检索、真实云模型或付费拍摄。
  资源限制与回退见[外部参考检索发布核查](SOURCE_TODOS_ANALYSIS.md#外部参考检索发布核查)。

### R43–R45 导演指令、交互默认值和提示编译

| 源行为 | 小白落点与证据 |
| --- | --- |
| R43 `prompts/director.md` 和 Pi 工具注册 | `dsh-worker/runtime.py` 装入安全策略和导演指令。原片和角色分别检索，官方立绘直接搜图，陌生角色先查设定。有效剧本确认沿用原回执。明确使用小白已注册的 `extract_qc` 和 `plan_patch`，模型由宿主设置。图片审看与付费授权独立。 |
| R44 `tools-catalog-research.ts` 卡片默认值及待处理事项 | `Tools.ask_user` 省略角色卡参数时补 image/multi，仍先做字段校验、目录版本固定和实际预览冻结。前端 `interactions.js` 依据已验证的角色令牌显示 avatar-grid。剧本卡沿用 script/confirm，来源分组由 `working_memory.format_tasks` 和 `append_tail` 在请求时携带。MySQL 只允许一张活动卡，待确认组仍保留。 |
| R45 `test_prompt_contracts.py` 角色身份、声音、原片、编辑及超时 | 小白使用 `orchestrator.init_run_plan`、`patch_run_stage`、`executor._submission_prompt`。原片未知结果只核对原请求，受控超时断言仅一次模型调用。跨画风豁免不解除多外角定妆要求。 |

- 51 项导演回归包含真实 Unix socket 的 MCP 工具列表和 SDK 启动参数捕获，SDK 构造器
  由测试替代。指令文件 12,078 字节，紧凑工具声明 24,449 字节，分别满足源的 12 KiB
  和 24 KiB 限制。小白保留额外的宿主安全策略，合并后的系统提示为 25,554 字节。
- 47 项工作记忆、分镜、剧本确认和角色适配专项通过。另有 24 项原预览和角色选择
  回归通过。最初单选归档用例时同进程执行了其他用例的错误请求，统一审查拒绝放行。
  固定原编号，以原类和方法单独执行该用例，原图和音频的归档引用核验通过。
  其他用例仍列在清单中。[发布复核](SOURCE_TODOS_CATALOG_SELECTION.md#导演默认值发布复核)
- 源测试中 10 项可直接对接核心的行为用历史测试素材回放。9 项原样通过，1 项在
  未绑定的错误角色编号上核对小白的 `material_reference_unbound` 后才适配到源异常类型。
  Pi 注册和上下文钩子在小白宿主按 R43、R44 验证。超时遵循小白原请求对账规则。
  小白 11 项编译测试首次因无工具过程证据未计通过，补录真实编译调用、落盘任务身份、
  数量及受控超时后统一审查通过。这些验证不包含线上模型输出或供应商扣费。

### R46 镜头有声检查

源 `execution/recovery._run_l0_video_tech_audit` 和 `_video_completion_fields` 由小白
`executor._execute_checked_video_shot` 调用 `video_read.generation_tech_fields`、
`automatic_tech_check` 完成，随原结果绑定 Take。复现主路由指定 sound、无对白且
无原生配乐时静音漏检，修复后在相同样片上比对布尔开、关和非布尔输入。明确开启
时静音阻断技术通过，保留供应商完成状态、原版本和文件内容。已保存的报告复用。
6 项带过程证据的 FFmpeg／授权范围测试和 17 项后期、原提示、定妆、
版本选择回归通过。真实供应商拍摄仍待验收。
[发布核对](SOURCE_TODOS_MIGRATION.md#镜头原声验收)

### R43–R46 回归范围

以 `tests/real_machine_cases.json` 的 `source_todos` 标签逐项比对，两次验收共 308 个
不同编号，302 项和 6 项分别通过，覆盖 47 个执行单元。其中 303 项允许受控依赖
或故障注入，5 项为浏览器契约。此前 1,351 项的编号、方法、验证层级和审查策略
完整保留，新增有声用例后总清单为 1,352 项。308 项结果仅覆盖本轮标签范围。
本次未执行整份清单，也不能从此推导十个无 Mock 端到端场景已通过。

### R47 定妆图依赖、跨轮恢复及原请求

源 `execution/design_stage.run_design_stage` 的空位补充逻辑落在小白
`executor._run_design_stage`，复用 `WaveControl`、依赖解析、工作区锁和原账本。
Media Worker 保留认领、续租、持久等待和恢复。并发仅在其创建的 CLI 一轮内有效。
对照旧版 `2ab0ceb`，B 已返回 pending 时两版都能在 A 完成的轮次启动 C。
B 本次调用尚未返回时，旧版未在受控屏障内启动 C，新版先合并 A 的新版本再启动 C。
不能据此宣称节省整张 B 的生成时间。源六组断言经调用适配回放通过，使用受控执行器。

普通与返修分别通过三次 `media.claim`、两次 `media.pause`、三个独立目录的
快照恢复。A、B、C 各一次生成意图。返修改前原单查询 3、3、2，改后 2、3、1。
保留已落地 Take，合并三个档位的查询，仍回收其他 accepted 任务。测试直接调用
Worker 使用的队列、作用域、快照和执行器，没有启动整套线上服务或真实付费。

严格清单 90/90 项通过，含 9 项图片依赖。原分镜模型移除用例首轮缺少过程记录，
补采后严格检查拦下未声明的错误。现在逐项核对 reserve 的 `storyboard_model_removed`
一次和原操作数 1，重跑通过。另 6 项 SQL 检查通过，修正历史测试缺失的解析步骤
及模型快照，去除分镜预检和预留事务各一次重复策略读取。总清单 1,355 项。
[执行与恢复](SOURCE_TODOS_GENERATION.md#图片依赖补位的设计与恢复矩阵) 和
[SQL 计数](V6_SQL_REVIEW.md#本次源项目同步后的变化) 记录范围与限制。

### R48 参考图与出镜范围

源 `world_design_patches` 的新增／更新、`shot_ops_patches.handle_add_shots_patch`、
`script_patches._apply_storyboard_cast` 对应小白 `orchestrator._apply_patch_stage_in_memory`、
`_apply_script_cast`、`_compile_storyboard_revision` 和 `design_bindings`。保留本地原版本归档、
准确引用与 SQL 授权校验。补测复现单镜定妆串入新增镜头、全局场景丢失、
剧本空镜仍带角色以及收窄绑定后新镜原图丢失，现已修复。显式空列表始终按无人出镜处理。
分镜整批替换保留只绑定过一个镜头的全局图，新增镜头不复制旧镜私有定妆。
两轮各 47 项严格专项通过，含真实计划编译、限定 CLI、SQL 和受控上游。
新增两项后清单为 1,357 项。另有整批替换、版本及台词编辑等 37 项本地验证。
[执行限制与发布](SOURCE_TODOS_GENERATION.md#后续镜头与出镜范围)

### R49 按指定原图返修

源 `shot_ops_patches.handle_qc_repair_patch` 和 `design_stage._ready_designs` 支持基于
上一版原图修订。小白 `orchestrator._set_design_edit_refs` 在方案编译时固定原版本，
不豁免 `shared.generation_scope` 的一般环路校验。原测试先复现自身被算作未完成依赖、
原版本缺失仍能保存。修复后用第二版存在但第一版选中的样例校验两种入口，
再次改变原身份即不匹配旧授权。真实隔离 SQL 和受控上游核对返修参数仅用原图、
下游参数仅用新图，每张一次提交。36 项本地验证与 52 项过程审查通过。
总清单 1,358 项。参见 [原版本约束](SOURCE_TODOS_GENERATION.md#定妆返修的原版本)。

### R50 编剧真机验收准备

从源项目的纯剧本、按行润色、转拍摄重新确认和分镜交接，逐项核对小白的编剧工具、
确认卡、分镜工具和最终工作区。三项部署验收独立登记，见[编剧证据要求](V6_LIVE_WORKFLOW_ACCEPTANCE.md#编剧与分镜交接)。
DSH 记录实际稿件发布，未增加模型请求、队列、线程或在线 SQL 查询。

隔离 MySQL、实际 CLI 和受控模型的 29 项严格验收通过，含真实工作区方案来源读取与跨账号拒绝。
另 54 项验收脚本和运行器回归通过。首轮测试日志夹具误覆盖 MCP 结束事件，被缺证据检查拦下，
调整夹具的事件顺序后通过。清单现有 1,361 项，新增的三项无 Mock 尚未在部署环境执行。

### R51 原片分析、追问与精查

源项目的原片、归档追问和精查对应小白 `video_analysis_a2a`、Media Worker 的
`reference_analyze` 任务与有版本的两个对象。登记三项[独立真机旅程](V6_LIVE_WORKFLOW_ACCEPTANCE.md#原片解析追问和精查)，
核对真实工具入口、原媒体任务、模型账本、CLI 命令、原视频及结果摘要。原片和精查分别需要实际准备与执行，
追问只允许原事实查询。未部署执行前不记无 Mock 通过。

严格回归 26/26，含新加入的冷启动精查。首次解析后修改隔离附件记录，另一工作目录按已冻结原视频
裁出 2 至 6 秒，实际时长 4 秒，两个版本均能按摘要取回。使用了真实 FFmpeg、MySQL 和本地对象传输，
解析内容由测试提供，模型请求数为零。另 71 项脚本和协议回归通过。清单现有 1,365 项。

### R52 编剧交接后的改稿、报价与逐句校验

源 `timing._writer_lines/_rewrite_writer_cues/_set_writer_action/_confirm_writer_dialogue`、
`script_patches` 和 `shot_ops_patches` 对应小白 [分镜原文契约](SOURCE_TODOS_PROMPTS.md#编剧分镜改稿与恢复)。
小白在原 SQL 事务里只核对方案版本、内容摘要与确认，CLI 在报价和新提交时复核当前镜头。
禁止临时副本写回授权。补齐改动作、手写提示词、增删句、说话人收缩、画外音、静默和返修节拍。
原任务仍按既有回执恢复，供应商执行边界未迁入导演。

复现时改词会丢失逐句检查，删掉最后一句仍显示说话人。严格检查另发现旧稿字幕前缀丢失和
历史脚本工具证据缺失。后续补测查出报价提前返回、静默返修按新模式定位旧句，均已修复。
手写提示词测试第二次写入初始版本后按该版本核对拒绝时的原工作区。7 组严格测试 74/74，
含真实 MySQL 和 CLI 改稿、实际字幕合片、生成回执及取消恢复。另 79 项本地测试通过。
交接使用受控模型，未消耗付费生成额度。清单新增一项，合计 1,366 项。

### R53 跨轮续办的验收边界

小白 `edit-worker/scheduler.py:run_category` 在每类任务内分别按新准入和续办槽位领取，
`main.execute` 启动的 CLI 内部再按定妆图并发上限调度。挂起后写入原工作区并释放租约。
旧重启用例对已完成任务也可能报告接管成功。现在要求重启前后均观察到唯一受理中原单，
原作业等待且未持有租约，最终核对原请求及产物。详见[重启检查](V6_LEGACY_PAID_BUDGET.md)。
只读查到两个实际媒体单元。隔离 MySQL 与受控服务命令 7 项、原预算组件 28 项通过。
三条查询 EXPLAIN 使用 ix_media_claim、uk_media_id、uk_provider_request。没有执行真实重启。

### R54 从选角到交付的原任务验证

源 `execution/design_stage.py:run_design_stage`、`execution/video_stage.py:run_video_stage` 及合片路径，
在小白分别由 DSH 的 `ask_user`、`request_approval`、`run_generation` 和 `post_assemble` 接入。
API 落原卡与审批决定，Media Worker 依原 SQL 作业执行、挂起和续办，CLI 只处理本轮请求。
新增 [四条真机入口](V6_LIVE_WORKFLOW_ACCEPTANCE.md#定妆图拍摄与交付)，覆盖源创作流程及小白独立授权、
持久恢复约束。逐次核对原卡、选择、报价、原提交和轮询，合片需绑定已交付视频。
与此前三条编剧、三条视频分析入口合计登记计划中的十条，公开清单共 1370 项。
首次本地回归有一处失败，保真度测试将四个新增 ID 计入旧集合。补充明确 ID 与依赖文件扫描，
保留旧集合 61 项断言。最终本地 93 项通过，含隔离 MySQL、实际 PNG 文件存取和 FFmpeg 解码，
以及受控重启与日志反例。这些结果不代表十条无 Mock 通过，未执行线上重启、付费生成或全量回归。

### R55 已失败批次在另一个 Media Worker 续办时继续停发

源 `execution/design_stage.py:run_design_stage` 与 `execution/video_stage.py:run_video_stage` 的本轮
致命失败会停止新启动。小白多次领取的边界还要保存停发决定。原实现同轮生效，但只要仍有已受理
兄弟，普通挂起可能丢掉停发。隔离 MySQL、真实 Worker 领取和释放、进程内 CLI 执行器与受控上游复现。
第一次已知一项失败、一项等待，第二次放慢失败项，原程序先查等待项，再发出未启动的第三项。
修复后两轮只查询等待项各一次，账本保持两条。证据 `fatal-drain-before1.log` 与
`fatal-stop-final1-acceptance.json`，用例 `test_terminal_error_survives_pause_and_reclaim_with_slow_failed_sibling`。

`edit-worker/main.py:generation_recovery_only` 检查已有结果，沿用 `media.pause` 原事务持久化
`recover_provider`。正常等待与本地容量不足仍按 `await_provider` 续办。详见[恢复矩阵](V6_CONTINUATION.md#跨轮停发)。
首次扩展 53 项有 49 通过、1 缺证据、3 未执行。在图片和视频队列补入原调用、跨进程领取和 SQL
身份核对后，原四项单跑通过，六套统一复跑 53 通过。另 37 项本地验证通过。旧解析 CLI 夹具
的两处失败独立复核。公开清单 1371 项。未发起供应商付费提交，未变更线上状态。

### R56 解析续办和命令参数作用域

两条旧验收还在发送早期单阶段 payload。现在通过 `worker.process` 和
`video_analysis_job.Execution` 逐次检查真实命令解析器，准备以原素材 ID 开始，
正式解析以任务及修订生成的冻结 ID 继续。两次均不带偶然存在的 plan ID，另外六类
工程命令仍保留它。900 秒从首次处理开始，前置耗时 180 秒，两次调用剩 710、700 秒。
缺起始时间和过期各拒绝一次，在传输和 CLI 之前结束。真实 owner 误带参数退出 2，
保留结构化错误且不回显私有参数。清单按五个方法分别标注检查项，修正仅覆盖末三项的错误。

首轮统一采集记录到两个截止时间错误、一次退出 2 和一次参数错误，经核对按各自故障点
逐条固定次数和返回值。复验 `worker-cli-strict2-acceptance.json` 四组 31/31，
验收框架本地 `worker-cli-unit-1.log` 65/65。解析部分控制时钟、存储和模型，
不计线上无 Mock 解析，不涉及供应商付费调用。

### R57 容量异常与跨轮停发

从 R55 反查 `edit-worker/main.py:execute_pinned_job`，发现容量错误以异常抛出时先于原请求
核对就进入普通等待。异常注入重现图片、视频共六个不安全的阶段转换，未调用真实供应商。
正常 CLI 返回逐项结果的路径不经过此分支。修复后异常统一先按当前租约检查原请求。
已受理项只回收，未知或提交中的原单进入对账，未停发且无在途、无副作用的容量异常仍等待。
没有增加常驻线程、远端请求、表或配置。见[部署恢复矩阵](V6_CONTINUATION.md#跨轮停发)。

- `capacity-raise-before1.log` 同时暴露旧优先级测试仍要求观察失败后开放新提交。调整为核实
  SQL 中原请求、状态、租约及 Redis 续期和清理。受控 CLI 抛错，真实 MySQL、Redis、Worker。
- 首轮集中采集缺预期故障，第二轮清理测试独立导入缺少 core 路径。补齐逐项观测、异常声明、
  清理入口依赖和子进程管道关闭后，`capacity-raise-prio3-acceptance.json` 5 组 57/57，
  其中优先级 21 项，含杀进程接管、单全局槽竞争。未出现资源警告。
- `capacity-raise-unit3.log` 102/102，`capacity-raise-budget1.log` 6/6。
  在一万条其他请求和本任务 300 条记录下，异常核对为原租约查询与计数各一次，
  EXPLAIN ANALYZE 显示 uk_provider_request 按 job_id 实查 300 行、返回 299 个已受理项。
  仅该异常分支增加这两条语句。此处未进行新增容量认证或付费测试。

### R58 相同视频内容的审核拒绝与回收

| 固定源入口 | 小白调用链与核对结果 |
| --- | --- |
| execution/cli_adapter 的 _extract_backend_code、_is_content_policy_error | 共享 provider 与 external_reconciliation 先判请求身份和终态，再由 video_policy.terminal_policy 检查任务、嵌套错误、details/data。源允许从文案推断切换，小白的未受理证据仍须符合供应商结构化契约。503 附带审核字样依然不准重发 |
| _video_input_fingerprint、video_stage._prepare_video_route_wire | core.executor 先编译实际提示词、图、音频、视频和时长，再由 shared.generation_inputs.prepared 按冻结的参数计算同字段 SHA-256。小白保存完整摘要，兼容源旧 16 位前缀，SQL 仅存摘要、模型及原对象引用 |
| video_stage._backfill_inflight_policy_fingerprints、recovery | 先匹配同 job、镜头、路由的原请求。续办和仅回收都使用原请求字段。旧账本从原输入对象按身份和大小校验恢复，缺失则不使用最新方案伪造历史 |
| _execute_single_video_shot、_aggregate_video_failures | 同镜头同模型的别名路由共享拦截。原请求优先，明确审核拒绝后不新建相同输入意图。保留先前实际失败，区分全拦截与混合失败。现有 Media Worker 以 shared.errors.media_failure 返回原任务事实，导演仍走原确认和授权 |
| 源 test_executor_fault 的不同模型备用路线 | 小白新方案只允许用户批准的冻结模型。源测试给定自由文本及另一模型，直接照搬会越过授权。小白用已授权输入的有界备用路由，拒绝相同模型相同内容的重复计费。原模型任务始终按原身份查询 |

原用例 `policy-repro1.log` 在受控供应商上观察到同一输入 3 次提交，两个已受理审核拒绝被记为普通失败。
修复后同模型同输入只提交一次；嵌套审核错误保留原任务号。补测旧输入归档、异步对账、查询优先、
已拒输入重试、修改提示词及不同引用顺序。首次预期摘要漏掉实际命令生成方式，现改为核对实际传输参数。
两项缺日志原因已补入结构化原码。两处历史测试按原归档还原并核对后再逐项断言账本，
其中删除和失租套件单独复跑 8/8。恢复要求见[部署矩阵](V6_CONTINUATION.md#视频审核拒绝与原输入)。

`policy-final2-acceptance.json` 九组复验 76/76，`policy-unit2.log` 本地 91/91。
真实隔离 SQL 及原输入读写，供应商受控，未作为线上付费验收。原 SQL 键与连接数不变，
每个新视频意图增加一个模型名和一份摘要，仅旧拒绝回执缺摘要时需要按原对象引用有界读取。

### R59 旧工作区原任务续办

源 execution 的 recovery 与 CLI 收集逻辑在小白由 executor._try_recover_inflight_task、
shared.provider 和 Media Worker.execute_pinned_job 分担。复核发现，旧工作区只有
active_task_id 时，首次 task get 返回运行中还会调用 task wait，最长两轮各八分钟。
旧路径已改为提交原任务的查询结果和工作区后让出执行槽。正常 SQL 请求继续走原账本。
单次查询超时和旧任务下一次排队期限见 [续办规范](V6_CONTINUATION.md)。
保留本地独立运行方式，Worker 内的等待入口加保护，不能调用长等待命令。

隔离 SQL 用例 test_legacy_image_releases_worker_between_original_task_queries
先复现一次 get 后多出 wait，再验证两个不同租约、起始时间相同、两次 get、零 wait、
零生成、零新增供应商账本、最终只收一个原任务产物。首轮夹具只改两张表的到期时间，
未更新 owner 队头，已改为等待真实队列到期。单测修正未提供 attempts 查询结果的夹具。
legacy-round-strict1 共 38 项均通过，legacy-round-unit2 共 51 项通过，
含图像与视频、过期、取消、身份冲突、只读查询超时和配置边界。供应商为受控回执。
这些证据不能替代线上原请求回收与付费真机验收。

反查实际 CLI 启动环境发现非默认的只读查询时限未传入隔离进程。
用 13 秒配置先复现子进程缺少该键，在 shared.business._run_cli 仅向生成子进程
转发该项。legacy-config-after 的 22 项环境与恢复测试通过。

### R60 模板逐镜回填与多段分镜

| 固定源入口及调用时机 | 小白的执行和恢复 | 对照及结果 |
| --- | --- | --- |
| orchestration/planners._resolve_storyboard_inputs 和 state_store._require_storyboard，立项时解析分镜 | DSH Tools.plan → segment_storyboards.references/read/resolve → Runtime.completed，在原工作区事务内 recheck。服务端绑定同会话的任务、版本和对象，编剧稿件经 validate_handoff 再核对 | 原实现只解析顶层任务，分段两镜被替换成六个默认镜头。修复后两镜、原布局和动作均保留。编译完成后并发修订拒绝原发布，工作区未变，临时文件回收 |
| script_blueprint.apply_blueprint_storyboard，固定蓝图编译后、保存前 | core.cli.plan-init → orchestrator.init_run_plan → plan_storyboards.template → 原 script 内存补丁。逐序对应 ID 并重写接力，保留角色、原片、质检、音轨和时间轴，要求整片确认 | 修复前固定模板接受残缺分镜但 script_output 为空。固定源的合成四镜模板实际编译后逐镜五秒、四条字幕、第二镜接力 filter_exec_001。单测拒绝错时长、错顺序、重复、静音镜头强加台词和缺原片 |
| plan_blended._namespace_segment_script，合并每段前移动字幕窗口并保留原稿 | _init_blended_plan → segment_script 和 _namespace_segment_items，重映射镜头与定妆引用、段内接力和字幕毫秒数。工作区 segments 保存原任务和稿件来源，confirmed_dialogue.writer_shot → submission_shot 在报价与提交时复核 | 首轮发现原场次与台词引用未落到镜头，已补齐。四镜模板加两镜自由段重新编译共六镜，后段首字幕 20250 毫秒。原稿链路核对时窗、版本、说话人、台词及未改稿通过、擅改拒绝。单段确认没有变成整片或付费批准 |
| 对目标的反查 | CLI 通过临时文件读有界原件，去重读取，按展开次数计算总大小，编译后再次按实际输出计量。原租约和工具回执兜底，不新开任务或线程池 | 重复注入、跨会话、版本变更、画幅、内容上限、清理已测。MCP 实际工具描述初次为 24820 字节，超过 24 KiB。精简重复描述到 24335 字节，保留字段和冲突检查，原上限未变，blend-routing2 八项通过 |

blend-strict1 中新原稿用例暴露字段丢失，同套件五项受进程失败影响，另七项计划工具测试缺少过程采集。
补采后 blend-plan1 有六项预期拒绝缺精确声明。补上拒绝码、次数与实际事件数据，
同参数重复拒绝补明 retry_limit=0，未放宽验收。blend-plan2 七项通过。
另在分模块回归中发现普通立项绕开了原编译器保存入口，恢复原路径，
仅单任务注入需追加原编号与修订后一次保存。blend-final2 八组共 49 项通过，
零缺证据。blend-unit4 88 项通过。
隔离 SQL、实际 CLI、对象文件和受控模型不替代云端无 Mock 验收。
本次涉及 M02、M03、M09、M10、M13，恢复矩阵见 [迁移契约](SOURCE_TODOS_MIGRATION.md)。

### R62 角色标识、空镜和素材确认

源 orchestration/cast_resolver._normalize_storyboard_slots、plan_free_create 和
patches/script_patches._storyboard_cast 按原槽位、角色名和顺序别名编译，保留角色和槽位的关系。
目标 core/design_bindings.resolve_slots、orchestrator 自由创作与修订、plan_storyboards.template、
script_handoff.bind_script_references 使用已绑定的键和唯一名字。保留显式空镜，
不把未知名称默认为全员。同名、旧版缺顺序时要求明确键，避免误选付费对象。
verify_compiled 原读未写入的 slot_ids，现从每镜实际 slot_bindings 和 bound_characters
交叉验证原素材与造型。仅原稿、场次、台词、已选角色及版本全部一致才能沿用创作确认。
固定模板拒绝 add_refs、ref_audios、active_task_id、takes 等非分镜字段。

cast-repro1 在改前复现别名两处报错和四个手写字段未拒绝。修复后用实际图片、
空镜恢复和持久化计划回读验证。cast-unit3 发现错误提示回归，恢复既有错误关键词。
cast-unit5 含验收工具检查 64/64。cast-strict1 通过 56 项，另有 7 项旧道具与场景测试
缺调用证据，补齐实际编译、审核和修改操作、独立素材身份及失败时原状态后 slots1 7/7。

### R63 专项清单与失败复验

基线 1,048 个 ID 和 selector 全部保留，新增 335 项均有 source_todos 标签，
另 33 项为关联原有场景。todos-stage9 首轮 356 项中 346 通过、1 失败、3 未识别、
6 待复核。单独启动 10 个 selector 后 ext1 通过 6 项，另 4 项缺过程证据。
已对导演真实 HTTP 请求、上游发送、SQL 模型登记和媒体原任务逐一核验。
修复两处日志缺错误阶段与结果数量。重复请求两次仅一次发出，记忆校验三次
拒绝且零上游请求，计数请求不占用模型账本，冲突回执只查原任务两次并保持未知。
ext2 10/10。以上均不代表线上无 Mock 场景，统一复跑另记。

### R64 专项场景、增量索引和混合活动回收

[84 项验收对照](SOURCE_TODOS_CASES.md)逐项关联唯一 ID、入口与证据。74 项已有分批证据，
10 项须在线上无 Mock 执行。全表 1,394 项，原有 1,048 项未丢失，新登记 346 项，
其中 379 项带追源标签（新增 346 项、原有 33 项）。以下数据按证据范围单列，不重复计数。

- `todos-stage10` 365/365，含追源 358 项及原槽位 7 项。单测 r10 共 153 个模块 1,220 项通过。
- [索引证据](SOURCE_TODOS_SEARCH.md) 10/10，增强全量切换场景再次通过。旧双实例竞争用例
  RM-MATERIAL-006 以原 selector 单独执行，`sdk-strict1` 1/1，未计作整个 expansion 套件通过。
- [资源回收](SOURCE_TODOS_CAPACITY.md) 混合活动 1/1，执行器受控。未将启用开关、十万行样本
  或短时回收等同长期承载能力。10 个线上场景和发布后全量回归尚待执行。

### R65 可选远程向量的真实调用点

反查源 `catalog._request_dense_embeddings` 与目标 `catalog_encoder.Encoder.rank` 时，
发现此前只有 `catalog_results` 展示理由，实际 dense_cos 固定为零。已沿原索引和查询入口补齐。
Indexer.write_projection → material_search.encoded_documents → catalog_embeddings.vectors，
API／DSH 原查询 → hybrid_candidates → 同一向量账本 → Milvus 稠密向量候选和冻结编码器排序。
原 SQL 版本过滤、付费图片／视频授权和 Media 租约不变。详见[恢复矩阵](SOURCE_TODOS_SEARCH.md)。

- `dense1` 控制端点验证了乱序回执、多次查询、相同输入并发、增量修改和模型切换。
  `dense2` 追加断连与 SQL 索引检查。并发请求中允许未获向量的调用直接按本地信号返回。
  断连后相同输入再查只观察到一次原号发送，unknown 不自动重发。
- `index-proof6` 11/11，`dense-cache1` 5/5，`dense-migration1` 12/12，
  使用独立数据库和真实 Milvus，远程向量为受控回环服务。没有访问外部向量供应商。
  相关单元与历史数据回归分批 93 项和 24 项，存在重叠。未验证启用外部服务时的集群峰值。
- 最新清单 1,395 个 ID，原 1,048 个不变，新增 347 个，追源标签 380 个。
  RM-TODOS-INDEX-011 作为补充验收，不挤占原 84 项中的云端名额。

### R66 会话清理与旧回归

M15 新增十张会话表后，`dense-db1` 中 250 个事件按百条分页删除时达到旧检查的 40 轮上限。
小白 `shared/conversation_deletion.py` 只在当前表为空且相邻两表都有指定索引时额外探测一次，
跨表清零主键，一次事务仍只写一批。未调整原上限。另从大于下一张表全部主键的旧位置恢复，
核对导演指针被删除和提交的新游标。保留素材锁序、原供应商身份、删除与退役投影的事务边界。
部署沿用原表和任务，旧删除进度可接续。回退保留扩展表，在有新任务时不得用旧表清单提前结案。

`dense-delete2` 原失败单项、`dense-db3` 7 项、`dense-scan4` 3 项通过。
`delete-strict1` 的 61 项含新表删除、分页索引、编剧历史页、素材引用、供应商未决保护。
`delete-final1` 业务退出正常但缺原始过程，5 待复核、2 未识别。逐项记录实际数据库名、
调用链与副作用数量后 `delete-final2` 6 项通过，库存巡检未区分三次数据规模。对 100、100、5
条异常分别要求一次原日志和准确数量后，`delete-final3` 7/7。在线巡检不修正漂移总数。

队列回归修正旧测试缺失冻结生成设置和把临时投影当作 Mock 路径的问题。
`queue-strict4` 29/30，唯一失败是测试仍期待模拟队列超时代码。删除错误覆盖，按实际
queue_wait_timeout / admission、准确任务号和次数断言。`queue-strict5` 清单 30/30，
原始脚本的 35 项均通过；另 5 项为清单外的内存测试，不作统一验收通过计数。

### R67 按源文件和函数反查实际入口

本轮对照固定源 a2c51887 和小白 e86e340，另含本节所述解析提示词修复。
[逐文件落点](SOURCE_TODOS_LANDING.tsv)从完整清单提取 core 64、GUI 25、
Pi 12、prompts 9 项。源路径相对 experiments/video-agent，目标路径相对仓库。
110 个源文件均存在，目标文件逐一检查。表中 R 编号回到本报告查行为和过程证据。
GUI 三张装饰图保留小白已有图标和按钮样式。用户新建会话、区分图像／视频确认
和查看历史的交互仍由原 Studio 处理。单机服务、文件锁和进程内会话未搬入线上。

[拆分模块逐函数落点](SOURCE_TODOS_FUNCTIONS.tsv)列出 execution、orchestration、
research 的 394 个顶层函数或类。源位置相对 core；prior_by_name 按上次源全 core
中的同名声明比较。144 项与实际列出的目标声明逐项比较 AST 一致，148 项同名有改动，
73 项在分布式或内联入口处理，23 项在原 patch 入口按阶段处理，6 项为源动态导入钩子，
列出目标静态模块调用入口。按名称或 AST 比对均无法证明调用、授权或故障行为，
不得把这 394 条加到验收通过数。

- 源 _has_writer_script 对应 confirmed_dialogue.writer_shot 的分段判定。
  _writer_review_pending 的授权约束落在 shared/media.py 和 script_confirmation.require_confirmed，
  通过 SQL 内容摘要核对当前方案。编剧来源本身不授予图片、视频或合片权限。
- 定妆图仍由 edit-worker/scheduler.run_category 领取。单次 core.cli 调用中，
  executor._run_design_stage 复用本轮有界并发，命令返回并完成写回才能放行依赖。
  单有任务号不能解锁后继。跨轮由 media.pause、原任务账本与下一次 claim 恢复。
  具体失败与停发见 R47、R55、R57 和 R59。
- 四个开关反查到 scriptwriters 的受理、agent_settings 与 agent_policy 的写入和生效、
  script_confirmation 的继承判定。站点搜索配置与源文件逐字节一致。源 happywan
  的 prime 参数落在 generation_profiles.VIDEO 两个声音分支，由 generation_settings
  和 generation_models 消费，保留小白默认 paiwo-v7。
- 其余 1122 条由完整清单追踪。素材库 683、模板 334 见[素材核对](SOURCE_TODOS_MATERIALS.md)
  和 R10/23/32；源删除不触发线上清理。57 个源测试文件与 33 个实验路径用于核查
  行为和质量，AB 评测脚本 2 个及单机启动脚本 3 个不作为小白运行服务。另含上述
  2 个 overlay 和 8 个说明、工程元数据及忽略配置。源实验输出不算小白运行证据。

反查 prompts/video_analyzer.md 到 prepare_query 的实际 system 消息时补齐无转写场景、
精查条件和 260 字中文回答指导。保留原响应协议与字节限制。无可定位证据时允许
窗口为空，建议不会触发额外操作。原 SQL 和媒体 Worker 严格复验 analysis-r67
共 17/17，通过的测试含受控模型，不能替代无 Mock。协议测试 8/8，含纯视觉输入和
越权个人偏好。unit-batch-r11 串行 154 个模块共 1228 项通过，含这 8 项，无跳过。
日志中的 owned cleanup fixture 是索引清理失败注入，预期抛错后验证主循环继续。

### R68 从设置入口反查静态发布

源 ops-drawer 的设置操作已进入 Studio，但反查实际发布目录发现首页依赖的
agent-settings.js 漏入发布清单。直接访问源目录的浏览器测试看不出这个问题。
旧检查的 TestClient 触发无关的对象存储和 SQL 启动要求。改为仅检查限流中间件，
单独启用真实隔离 Nginx。修复前 static-red2 在上游不可用时访问该脚本实得 503。

已在 scripts/publish_frontend.py 增加依赖，render_ingress 从同一清单生成精确静态路由。
static-green2 用 17 个发布文件，在上游不可用时逐页提取首页、素材馆与登录页引用，
核对 JS/CSS 全字节、缓存与 CSP。真实 Chromium 验证设置入口、等待页草稿、
分角色编辑和权限撤销，设置 API 使用受控响应。线上还须重载后再验证实际响应。
运维复测入口为 tests/check_frontend_availability.py，设置页源入口见 R09、R12、R26。
[最新十万到达对照](SOURCE_TODOS_CAPACITY.md#7227029-复测)已复读六份日志。

### R69 真实历史结构、停写及恢复

候选 e6036f8 前的 365 项受控集合 todos-stage11 全部通过，随后补验 R68 的发布脚本。
index-proof7 对 11 项隔离 MySQL／Milvus 的严格复验全部通过。累计集合不与上次复跑相加。
本轮在 da121b8 停写后取得完整快照。初次演练管理连接误指向已锁原库，被维护锁拒绝，
未改表即恢复旧版服务。使用不绑定原库的独立连接创建空隔离库，恢复 82 张表 208235 行、
12 个触发器及协议过程。结构预检拒绝审批表的历史布局。再逐个对照，索引构建表也存在
历史声明顺序差异。见[两项精确匹配](SOURCE_TODOS_MIGRATION.md#已有审批与索引构建表的精确匹配)。
新增历史布局随完整恢复及重复迁移用例执行，schema-r69 12/12，布局与权限单测 9/9。
迁移路径变更未改线上消息、媒体、查询、锁范围和容量配置。

### R70 历史方案到定妆审看的迁移

完整快照复原后，R69 的结构升级连续两遍通过。继续转换时 generation_scope.prepare
对缺版本归档按现行可执行方案校验，触发拒绝。只读核对 133 个原工作区对象，70 个有版本，
63 个无版本且没有现行 generation_plans，其中 5 个保留完成的图片。回查
migrate_v6_source_data 对不可执行历史归档的原定义，convert_design_reviews 现保留相同
归档并检查现行生成投影冲突，不放宽在线 prepare、确认和付费边界。
两轮受控专项 archive-r70、archive-r71 各 31 项通过，后者采用每页一次归档冲突检查。
[SQL 与归档边界](SOURCE_TODOS_DESIGN_REVIEW.md#旧版归档的离线处理)。
没有现行投影的历史对象不能据此变成可拍方案。

### R71 线上运行版本与任务调度复核（2026-12-20）

固定源和实现基线见文首。GitHub 分支 `feat/source-todos-20261219` 已推送
`91ea92394938ac86cfa548ecd1e105e775063819`。00:57 停写前核对活动任务和连接，
保存配置、程序及数据库备份。前次备份按 82 表、208235 行恢复演练，触发器已复原，
转换演练使用原对象只读输入。正式迁移完成后 96 表、12 个触发器，转换 6 份分镜，
保留 3 条历史参考调度记录。定妆审看处理 70 份方案，63 份不可执行旧归档仍保留。
演练发现的两类历史兼容问题与复验证据见 R69、R70。

00:59 启动后，1148 个 Git 跟踪文件与运行目录逐字节一致。9 个服务可用，无自动重启。
使用不可变目录 `frontend-e6036f8`，从该提交到运行版本前端内容没变。Nginx 检查和
重载成功，原有其他站点重复 MIME 警告保留。经入口核验首页和静态文件哈希、健康、
限额、准入和未登录会话的 401。编剧、会话模型覆盖、个人提示词和剧本确认继承均开启。
五个角色的 SQL 策略均未覆盖默认模型，拍摄使用 `paiwo-v7`。未额外授予站点管理员。

- `edit-worker/scheduler.py:run_category` 根据新任务和续办各自的空位调用
  `media.claim`。原任务租约由 Media Worker 持有，定妆图共用原生成任务。
- `core/executor.py:_run_design_stage` 的线程池在本次变更前就存在。单次调用并发上限
  取请求限制、配置和目标数的最小值，现场配置为 2。原实现等整批命令返回，
  现在用 `wait(..., FIRST_COMPLETED)` 收取先完成的命令，逐张调用
  `_merge_design_result`。新图成功写回后才重算依赖和授权。返修中的旧图、
  仅有任务号的结果均不计为本轮完成。发现错误时先收回在途结果，并按原尝试对账。
- 所有在执行的本地命令交回结果后，若仍有云端任务待查，
  `edit-worker/main.py:execute_pinned_job` 经 `media.pause` 保存进度并让出执行位。
  下次领取由续办池按原任务继续。没有为每张图增加常驻线程或独立队列。
  该改动不能消除两次领取之间的轮询间隔。真实生图尚待付费专项验证。

索引 v3 就绪后再开放 API。5340 份素材与有效目录一致，目录 revision 5856，
起点和追平位置均为 6275。旧 v2 进入 unloaded，仍保留记录。首次用“人物”作非空
断言失败，随后针对同一目录跑源算法，六组查询返回量均一致，另 15 个样本首位一致。
没有为通过断言修改召回和排序。索引卸载不代表物理删除。

### R72 原稿转拍的首次线上失败及修复

在 91ea923 上，`online-writer1` 的编剧创建和 `online-revision1` 的两轮局部改稿
都通过业务与过程验收，原任务分别绑定 1、2 次编剧操作。两个用例均没有媒体任务。
`online-board1` 第一轮交稿成功，第二轮未拿到转拍确认卡。按本用例原会话的
checkpoint 核对，工具只声明对象，导演尝试 total_duration_sec、need_storyboard、
resolution 等错误键。CLI 六次拒绝输入，未增加原稿版本，未调用分镜或发起拍摄。
业务失败保留，不以两轮均为 completed 替代。

`379d9c8` 将编剧转拍的参数定义交给 `shared/script_edits.py`，区别于
`plan_init` 的概要字段。DSH 的工具注册明确提供六个字段及类型，导演提示写明
时长和画幅。宿主读取对象前及 CLI 解析后复用同一校验，随后仍按合并后的原稿检查
对白时长、画幅和冻结的模型。沿用原任务、修订、租约和确定性转换，不新增表、
远程调用或队列。导演提示和全工具定义仍分别受 12 KiB 和 24 KiB 限制。

首轮单测没有载入隔离 SQL 环境，补齐环境后 `video-schema2` 57 项通过。
`board-fix1` 的 16 项受控工具、SQL 与原稿确认全部通过，包含只请求一次编剧模型
就能转拍的断言。01:08 在无活动任务时备份配置与程序并更新三个导演实例，其他服务
无须重启。GitHub 分支已推送该版本，线上核对 1148 个文件、入口和 9 个服务。

复跑 `online-board2` 使用独立会话与证据目录。三轮结束，一份原稿经确定性转换得到
第 2 版，确认后原分镜任务注入唯一方案。方案含 4 镜，原对白、18 秒、9:16 核对通过。
真实工具绑定 3 次，API 87 条、DSH 127 条观测，过程错误为零，无媒体生成。
原失败用例保留，未以新结果覆盖。

### R73 原片事实和独立关键帧

`online-analysis1` 中原媒体任务和两个导演轮次均结束，归档实际错把拼图中的多帧
当作同一画面。原始视频前 4 秒左侧红块，后 4 秒右侧蓝块，归档中间出现了凭空
增加的红蓝同框。按原断言判失败，原片和回执保留。比对源与目标的
`video_read._call_keyframe_grid_vlm`，二者均有网格顺序提示，文字提示不足以避免误判。

`469e335` 在 `web_research._decompose_single_clip` 中将本地网格还原为独立画面，
标签、逐帧摘要写入原请求指纹。仍由 Media Worker 走原模型账本，每段只发一次请求。
源的外部图文拼图、审片和旧任务不改，见[解析与恢复边界](SOURCE_TODOS_ANALYSIS.md)。
重新生成并校验 394 行函数落点。首轮本地模块缩进错误已修正。像素检查从缩放
整图到两个像素改为检查两个方块的中心像素，保留真实用例的原始时间容差。
`frames-b2` 的 4 个旧检索用例缺过程证据，补齐工具调用、候选身份、原超时和
拒绝次数后，`frames-b3` 28 项均通过。另有 51 项关联测试和 67 项验收器测试通过。

01:17 完成两台媒体实例的停机更新，配置与上版程序保留，9 个服务健康，
1148 个跟踪文件哈希、首页和静态资源一致。新会话 `online-analysis2` 中
原始观察区分了左红和右蓝，估计切点在 3.5 秒，与 4 秒实际切点相差 0.5 秒，
在原容差 0.75 秒内。通过业务和过程验收，未改变阈值。抽样时间不等于逐帧精确切点。

`online-query1` 与 `online-refine1` 各自使用新会话和独立上传。各有两次准确的任务调用
绑定。第一次追问按原归档回答，原视频没有重复预处理，原报告摘要未变。精查保留原片
第 2 到第 6 秒的窗口并产生新分析版本。两项均通过业务与过程验收，无观察到的错误。
六个线上已通过场景的测试身份及原请求均按用例契约留存复核，未自动重放。

### R74 线上回归与既有视频选择失败

解析修复后的 `post-todos` 365 项通过。此前六项新链路线上结果见 R71–R73，仍缺
四项付费生成。旧失败 RM-USER-SIMPLE-001 已补充过程判定，75 项关联测试通过，
`online-help1` 实测一次导演模型调用、无工具和立项，业务及过程均通过，测试身份已清理。

RM-V6-LIVE-REFERENCE-001 的 `online-reference1` 找到两个视频。首次发卡把封面字段
附在视频选项，工具拒绝后才正确发卡。用户选中后来源在补取分 P 元数据时返回 HTTP 412，
小白把它显示成程序异常。现已同步导演和工具说明，限定视频令牌，明确来源异常改走
可读的非重试错误，详见[解析边界](SOURCE_TODOS_ANALYSIS.md)。61 项关联测试和
`ref-r74` 46 项受控验收通过。原失败保留，不以封面替代视频或修改成功条件。

### R75 筛选参数和审片原请求复核

`49dfded` 部署后 9 个服务健康、1149 个跟踪文件一致。原失败的新会话
`online-reference2` 在发卡前终止，多个候选详情返回 412，图片筛选模型以 length
结束。两个导演轮次已结束，唯一后台检索任务失败。没有重放，不算通过。
源 image_search 的筛选参数与小白账本均为 512 个输出 token 且关闭思考。小白实际
仅传 200 个且未关闭思考，已修为按登记参数发出，未将截断结果视为成功。
50 项测试通过，另验证实际回环请求等待 26 秒后可正常完成。见[部署说明](SOURCE_TODOS_ANALYSIS.md)。

`filter-r75-strict` 55 项初测中，旧审片用例仅切换任务类型，缺原解析范围而被拒绝，
导致 26 项同套件未通过。已使用实际模型策略、原片引用、解析归档、步骤和租约，
并分别验证步骤中的输入摘要和网关请求身份。初次把摘要当请求号的断言已纠正。
`filter-r75b` 审片 26、源检索 4、角色发现 3，合计 33 项严验通过。其余 22 个
历史 V4 用例单独执行均通过业务断言，但统一过程判定只有 2 项通过、15 待复核、
5 未识别，未将后 20 项计入验收。这 22 项不属于本次 380 项追源范围。

### R76 当前部署与来源异常复验

01:38 已部署 `a209bab`。切换前后无活动用户任务，备份程序与配置，数据库兼容检查、
Nginx、首页与 17 个静态资源、9 个服务及 1149 个跟踪文件核验通过，未观察到自动重启。
在新会话 `online-reference3` 中检索成功，导演只调用一次 ask_user，
收到选择后只调用一次 reference_analyze。B 站详情接口返回 HTTP 412，原片始终无法读取。
唯一解析作业以 reference_source_unavailable / reference_metadata 失败，4 个导演轮次
均已结束。核对最终回复已说明来源拒绝访问、未看到视频、可上传原片或改用可访问链接。
未自动重发，未把封面当成原片。此次不一定经过图片筛选模型，不能据此断言云端筛选
不再截断。旧用例 RM-V6-LIVE-REFERENCE-001 的业务及完整工具路径验收仍然失败。

旧版 6 个失败 ID 中直接帮助已经通过，上述 1 项受来源阻断。尚未对历史素材导出
RM-EXPORT-LIVE-001、002 及上传后剪辑 RM-UPLOAD-EDIT-002、003 扩批。
转入全量前需复验其原失败，不能以历史成功产物或本次其他链路的记录代替。
上轮待复核的旧用例不自动改判，V4 证据缺口见 R75。

`post-mix` 1 项、`post-index` 11 项均在 `a209bab` 通过，使用隔离依赖。
线上只读复核 v3 ready，5340 份，基准和公共游标均为 6275，revision 5856。
v2 已卸载，尚保留一个历史集合。当前回收策略为 86400 秒宽限且保留最近两个
符合条件的旧集合，未把卸载说成物理删除。

### R77 付费专项开始前后

用户已授权本轮新专项最多 10000 credits。首轮 `paid-design1` 在付费之前因为
定妆图未绑定原镜头而停止。没有供应商提交。定位与部署见[实测记录](V6_LIVE_WORKFLOW_ACCEPTANCE.md)。
`paid1-strict` 72 项、`paidquote1` 新增 1 项通过。修正测试调用的参数名、加载隔离
SQL 环境后 `paid1d` 51 项通过，含日志、恢复、预算、原片验图及错误绑定键。
新增 RM-NEXT-QUOTE-003，当前共 1396 项，其中 381 项追源，原 380 项基线表保留。

### R78 生成输入隔离和原任务验收

a78ff8d 的第二个独立账号完成角色单选、定妆绑定、剧本确认和 25 credits 报价批准。
首次 plan_init 误传数组，修正后立项。真正生成前，Media CLI 在 DATA 根目录创建
临时文件遭 Landlock 拒绝。原 job 失败，供应商记录为零，余额 982540 未变，冻结为零。
未重放已消费审批。保留原错误与失败报告。

定妆和视频共用的原始输入现在经同一 Media Worker 的私有连接存取。源与目标的
Take 语义、宿主与 CLI 分工、重启与回滚边界见 [生成历史](SOURCE_TODOS_TAKE_INPUTS.md)。
两组本地回归分别 37 和 55 项通过，部分重叠。统一验收 archive-verify1 的原始输入
10 项通过，RM-FAULT-013 首次缺少过程和工具路径证据。补齐真实父子进程归档日志、
SQL 原请求、唯一 HTTP POST 和查询断言后，land-evidence2 同一 selector 复测通过。
上游为受控 HTTP，仍需独立真实拍摄验收。

### R79 首次真实出图与审图纠错

7cd93d7 独立定妆流程一次提交、一次验图，原图完整解码，人工核对为白底青色金属
玩具机器人，挥手且主体完整。原始输入、Take、选图、三次交互回执均核对成功。
业务完成，过程失败。ask_user 第一次用 single 与 asset:，第二次仍使用 asset:，
第三次才使用正确设计编号。保留原过程失败。DSH 的工具描述、导演提示和工作记忆
统一要求单张 multi 与 design: 编号，修正动态记忆中旧工具名 extract_qc_sheet。
未放宽版本、权限、工具错误和日志门槛。

真实 2K 单图原估算 25，账户余额 982540 降到 982480，冻结由 0 到 60 再到 0。
原任务查询无明确费用字段。固定源和原目标共用单一估值，小白现按冻结生图模型覆盖
单张估算，默认模型 seedream-5.0-pro 设 60。计价和回滚见
[真实工作流](V6_LIVE_WORKFLOW_ACCEPTANCE.md)。本地 93 项通过。统一验收
price-card1 通过 32 项，两个旧报价用例缺独立证据。三种报价现共用实际 CLI 与
原文件不变性检查，price-card2 三项通过。

### R80 定妆和图生视频的真实复验

4911043 的独立定妆用例，60 credits 估算与余额变化相符，三视图为同一青色金属
玩具，完整解码。单次审图调用正确。业务通过，过程失败。在采集期间做维护入口
预检产生一条 HTTP 405，日志只有 request 和 trace，无可独立对证的业务身份。
保留原始未归属错误，不豁免，不为补日志重发同一请求。维护探测改到采集窗口外。

独立图生视频用例新账号通过业务及内外两层过程验收。一次 2K 图和一次 paiwo-v7
视频，均为原任务，验图一次。实际参考图与选图字节相同，视频 ref2v，竖屏 720×1280，
5.041667 秒，无音轨，全片解码成功。人工复核原图和每半秒抽帧，黑色面罩和胸前心形
与原图一致，角色站在白桌上转身并抬手挥动。未观察到换人或多角色。最后推近，
部分帧手掌到达画面边缘。原估算 60 和 375，余额分段减少 60 和 300，冻结归零。
按本地模型与分辨率配置校准后续估价，不重写本轮回执。

### R81 首次真实交付与同图确认丢失

788ad5a 版本的 720p 估价修复通过本地 93 项及 video-estimate1 的 12 项严验。
paid-delivery1 的定妆 60 和视频 300 均与阶段余额变化相符，冻结已清，余额 981700。
拍摄按原图 ref2v，原始选图字节核对一致。人工复核原图及 5.041667 秒无声竖屏抽帧，
机器人保留黑面罩与黄色胸灯，转身、挥手、点头。两个供应商请求均已完成且各提交一次。
合片批准前因选图状态变为 pending 终止。原 post 审批未消费，无 post 作业，
业务与过程失败，保留原证据。

固定源在本地继续使用同一张图。小白由导演恢复文件、修改后期设置并重发工作区清单，
对同一张图片重新上传导致存储标识变化。当前在共享对象层保留原附件身份，继续由
设计审图和生成范围的原校验判断变化。见[原始对照与测试](V6_LIVE_WORKFLOW_ACCEPTANCE.md#合片修改与已选附件)。
本地 27 和 83 项分别通过，部分重叠。post-identity1 的 32 项统一验收通过，
覆盖后期修改、同路径换图、确认回滚、旧卡、真实 API、工具与工作区预检。
新增 RM-TODOS-DESIGN-REVIEW-020 和 RM-V6-MATERIAL-EXPORT-LIMIT-002。
R76 的 5340 指检索文档，实际有效素材 5326 包，详见[计数核对](V6_MATERIAL_EXPORT_LIMIT.md#追源后全库项数)。

### R82 合片复验与发布

GitHub 3c3196b 在 09:00 发布。已备份部署代码和配置，切换前后无在途作业或导出。
未改表结构。发布后核对 1152 个文件，9 个进程实际项数限额均为 6000，数据库兼容检查、
Nginx 配置、首页、17 个静态文件及 API 检查通过，未更换前端。

paid-delivery2 经新会话确认原角色、剧本、定妆图、V7 和合片，业务及两层过程验收通过。
两次生成均只有一个实际提交，原选图与视频参考字节相同，plan_patch 修改后期时保留确认。
图片 60、视频 300、合片 0，账户 981700 至 981340、冻结清零。原镜头 5.041667 秒无音轨，
合片 5.083333 秒，720×1280。审核原图和每半秒原片与合片抽帧，机器人头顶菱形与双眼一致，
侧身转正、先单手后双手挥动，后半段推近有手及下半身出画，合片首尾有淡入淡出。
全片解码，与原 Take、原任务和输出文件一致。合片有一条音轨，
另解码为 16 kHz 单声道的 81237 个 PCM 样本全为零。

### R83 执行中恢复与累计消耗

3c3196b 的 paid-recovery1 通过业务和内外两层过程验收。确认无在途任务，备份入口
与环境，短时拒绝外部写入，保留首页和读取。09:04:59 复核隔离。原视频受理、仍待回执
且租约释放后，仅重启两台 Media Worker 一次。两个 PID 和 InvocationID 全部更换，
自动重启次数为零，仍能查到同一 accepted 任务。09:07:36 恢复入口并核对原配置字节和
Nginx 检查。最终请求键、任务号、Take、选图字节均保持一致，供应商视频提交一次。
原图为青色机器人，抽帧可见同一机器人坐在白桌上挥手和歪头，部分手掌贴边。
720×1280、5.041667 秒，无音轨，完整解码。阶段实减 60 和 300。

从 982540 到 980980，冻结清零。按实际账户变化计，单图六次共 360，视频四次共 1200，
合片一次零积分，合计 1560。原任务查询没有独立计费字段，余额变化不能当作供应商分项账单。
每次启动分配的预算上限合计 2800，未超过本轮四个新增用例授权的 10000。
模型、存储与沙箱费用不在 Updream 余额核算内。保留首次失败、未消费的零积分审批和
原始会话，没有自动重启脚本、重放扣费或以其他三个用例的审图覆盖独立定妆的过程失败。

### R84 历史上传剪辑复查

3c3196b 的 online-claude1 完成云端剪辑。原六种附件按名和字节校验，92×60 的 PNG
四边均为 6 像素，3840 个前景像素且没有半透明残点。沙箱已回收，账号归档、会话删除受理，
供应商生成请求为零。脚本在读取二进制时使用未安装的 xxd，保留过程失败。已补充
[沙箱命令探测](V6_HARNESS_ACCEPTANCE.md#二进制附件检查)。

### R85 原上传与导出过程复查

734ec45 上 online-claude2 的六件附件和全部像素复核通过，尺寸、边距、前景数量和 R84
一致。沙箱已回收，会话删除受理，账号归档，无生成请求。脚本在 ZIP 出现前执行存在性
断言，业务完成，过程失败。已补充三种 Harness 的生成与验证顺序，保留原失败记录。

历史素材导出的两个真实入口原来总是缺失远端过程。此轮给两台 Media Worker 的原执行
入口补三个阶段的原始回执，每次执行两条定长字段日志，不按包数放大，不新增队列、
线程、远程调用或 SQL。API、DSH、网关、Indexer 的服务行为不变。独立验收同时检查
原任务、原 SQL 终态、归档字节和旧凭证的拒绝回执。详见[原导出验收](V6_LIVE_EXPORT_ACCEPTANCE.md)。

### R86 真实导出上线前复核

online-export1 在注册后首次查素材被拒绝，API 原因为 session_missing。没有原导出
请求或在途转存。保留原账号和失败证据，修复了验收客户端的部署子路径。全库 5326 个
package_ref 合计 25.47 GiB，超出原先 20 GiB 限制。部署参数、两槽磁盘预留和验证边界
见[原包字节预算](V6_MATERIAL_EXPORT_LIMIT.md)。

### R87 真实选中导出与副本删除检查

8c94d02 已核对九个进程统一配置，旧任务为空。online-export2 通过正式路径提交了自有
两个任务。五个包对应 20326138 字节 ZIP，浏览器单包 17262312 字节。两者独立下载
SHA、转存、旧链接跳转和清理均通过，账号及任务归档。主动探测已删除的两份临时对象
产生两次 404，原清单没有提前声明，保留过程失败。后续验收精确绑定原对象和请求，
并按不同工具分别声明，不能用该新策略回填旧报告。

### R88 选中素材的完整导出复验

`6f32ea7` 上的 online-export3 通过业务、过程和工具路径验收。五个原包逐个比对
20,323,825 字节，压缩包 20,326,138 字节。Chromium 单包下载 17,262,312 字节。
两项按原任务核对源副本删除、旧链接 302、HEAD 跳转、新链接直达与 BOS 全量下载
SHA-256，两个自有任务归档，注销后原会话被拒绝。复送原幂等请求没有创建第三个任务。
原 online-export1、2 的失败保留，不能用本条推断全库导出成功。

### R89 固定源重新比对

按 `80c7105..a2c5188` 关闭重命名推断，逐路径比对[差异文件](SOURCE_TODOS_SOURCE_FILES.tsv)
共 1,232 行，新增 134、修改 71、删除 1,027。110 个主要文件的源 Git blob 与复核副本一致，
93 个小白目标路径存在。针对拆分的 research、orchestration、execution 三个目录，
重列顶层函数和类，与[函数对照](SOURCE_TODOS_FUNCTIONS.tsv)逐一核对名称及起止行。
394 个入口均已定位，其中 AST 相同 144、同名适配 148、分布或内联 73、分派分支 23、
静态钩子入口 6。额外核对 WaveControl.ready 的所属类和 23 个实际分支的 stage。
目标为 `6f32ea7`，上述复核只证明范围和定位，具体行为、差异和真机依据分列在 M01–M16。

### R90 全量入口复审

以 `da121b8` 比对 1,048 个历史 ID。原 suite 文件和 selector 名称全部保留，当前
1,398 项使用 187 个入口文件，文件均存在，入口、selector 与执行参数组合无重复。
五个 CLI 契约用例的清单断言按实际方法核对，分别验证参数诊断、研究命令排除无关
方案、媒体保留方案、过期请求禁止准备、准备计入原期限。保留原负向业务检查，
两项更正为受控依赖。预览归档和 3,175 份导出的入口明确限定原方法，
避免在同一文件新增其他方法时连带重复执行。新增 6,000／6,001 边界另有独立 ID。

按清单保真程度划分，受控故障 1,085、真实依赖 197、无 Mock 端到端 75、浏览器契约 39、
隔离容量 2。38 项要求付费开关且均独占，包括本轮四项，不能把 10,000 credits
专项授权扩到其他生成场景。以上只统计入口，未运行的用例不能计入通过数。

### R91 全库原包导出与转存

`6f32ea7` 上的 online-exportall1 历时 2,235.849 秒，业务和外层独立验收通过。
原幂等请求仅一个任务，5,326 份合计 27,350,135,584 字节。下载的 ZIP 共
27,352,494,072 字节。按 64 条一批查询原素材及准确版本，逐个解包核对 SHA-256
与大小。第一次转存完成，远端完整回读、独立客户端全量下载和摘要都通过。
临时文件、宿主副本、转存租约均已释放，旧链接跳转和新链接直达有效，自有账号和
任务归档。10 条工具事件，2 条预期信号分别为已删除副本 404 与注销后访问 401。

从对应进程的 /proc 状态读取，打包进程存活期间观测到的 VmHWM 为 193 MiB，
转存进程为 192 MiB，后者验远端时 VmRSS 降至约 49 MiB。单进程高水位受采样
时刻限制，未包括对象存储和系统页缓存，不能当作全服务或多任务并发峰值。

### R92 发现任务的原始过程和工具证据

R75 的 22 个历史用例在 discovery-strict1 独立执行，全部通过。共记录 194 条工具
事件，18 条错误观察均按预先声明的用例、阶段、次数和测量数据核对。只改其中 12 项
的故障策略。入队时登记原任务，完结按有界 SQL 复核父任务与队列，模型请求逐条
比对原 job 和实际终态。四次并发占位实际成功一次、拒绝三次，聚合为一次受控并发
调用回执。停滞的本地 HTTP 验证真实子进程超时与取消。业务断言和原失败报告均保留。
另有验收器单元回归 67 项通过。以上未调用真实云模型，不计入 383 项追源统计。

本次只改测试、清单生成器、规范和报告，业务服务、数据库、队列、配置与前端不变。
按原部署流程备份并核验后同步提交，无须重启或重新发布前端。回退为恢复前一提交的
测试、清单与说明文件，原始私有验收结果不覆盖。

### R93 原上传剪辑的两个 Harness

`ec5ebff` 已推送并部署，9 个服务、1,153 个文件、首页及 17 项静态资源核对通过。
部署后 discovery-post1 再次通过 22 项。online-claude3 通过，160.035 秒，22 条工具事件，
0 个过程错误。真实云沙箱执行一次，6 份输入逐字节校验，抠图 92×60，四侧各 6 像素，
3,840 个前景像素，全图 RGBA 校验无残余。仅一个完成事件，无媒体生成，沙箱已回收，
原账号归档，异步清理已退出活动队列。

online-codex1 保留失败。首个模型请求的原网关记录和上游回执一致，HTTP 401，状态
rejected，原作业失败，没有再次提交。原分配 retired 且有清理回执。测试账号和会话
保留排查。运行进程的上游地址、凭证和型号与部署配置相符。需先恢复网关专用上游
鉴权，不能改用其他 Harness 的凭证或以 Claude 通过替代。

### R94 独立定妆的选图后停止与原确认复核

工作区附件引用修复后，`ec5ebff` 的 paid-design5 使用新账号和新审批，原 paid-design4
的 405 过程失败保留。新流程 133.656 秒，角色单选、剧本确认、独立批准、原图审查
与选图均完成。一次图像请求、一次 extract_qc，无视频审批或视频请求。内外两层
过程检查通过，26 条工具事件、0 错误。原图 1,936,307 字节，完全解码，人工复查
为浅底青色金属玩具，单一主体完整。以冻结输入核对 seedream-5.0-pro，1K，3:4。
相同模型此前为 2K。此次估算 60，余额 980980 到 980950，冻结归零。各次调用上限
合计 2,860，实际累计账户减少 1,590，未超过本轮 10,000。账户变动不能视为逐笔账单。

### R95 图片分辨率估算的实际落点

源单张固定估值在小白保留为默认。根据 R94 增加模型和分辨率覆盖，生图实际路由、
使用时机及回滚见[报价设置](SOURCE_TODOS_DESIGN_SETTINGS.md)。既有 1K 冷 Worker
改图用例明确断言 30，批量组合增加 1K、2K 和未配置 4K 的预算、执行及重复回执验证。
sizes-strict1 的 12 项统一验收通过。重新比对 394 个源函数和目标入口，更新移动的行号。

### R96 发布后回查与放行条件

`b86cd583fb463932bfe4d9853bd5d570824eb800` 已推送并部署。10:20 核对无在途任务，
备份代码配置并停三台 DSH 和两台 Media Worker，再次核对空闲后同步，恢复全部实例。
数据库结构要求未变，兼容性、Nginx、9 个服务、全部 1,153 个跟踪文件、首页、17 项
前端资源和接口检查通过。前端继续使用不可变目录 frontend-e6036f8。

发布前 105 项回归通过。部署后使用原定妆 4 和 5 的冻结输入和方案，读回原请求
有效规格，已完成项的待生成费用均为 0。在内存副本上计算待生成单价，2K 为 60、
1K 为 30。两个已提交 Take 仍各记历史估值 60，未写回方案或重发生成。sizes-post1
的 12 项、sizes-dependencies1 的 17 项逐例验收通过，其中 27 项属于追源范围。
pressure-candidate9 的十万 HTTP 到达及六份日志独立回放通过，详见[容量报告](SOURCE_TODOS_CAPACITY.md)。

复查[用例表](SOURCE_TODOS_ACCEPTANCE.md)的 ID、入口、selector、Git 版本、业务结果、
过程状态、错误与工具事件计数，18 个批次去重 383 项，含线上 10 项。核验关联批次
150 份外层采集文件的完整标记、实际长度和 SHA-256，共 8,591,992 字节。该检查不能
替代新版本全量回归。原片来源拒绝与 Codex 上游鉴权尚未恢复，原失败保留。未启动
全量，未更换模型、伪造来源结果或将专项预算转给其他付费用例。

### R97 Codex 鉴权复验与 B 站来源对照

12 月 20 日 10:30 核对线上无在途用户任务，备份网关配置，仅替换 Codex 上游凭证，
重启模型网关并核对进程实效。上游地址、模型、Claude 配置、准入和集群预算均未改动。
原 online-codex1 的拒绝和失败记录保留。使用新账号和会话重跑 RM-UPLOAD-EDIT-003
（online-codex2），129.583 秒，业务和过程验收均通过，10 条工具事件，0 个过程错误。
两轮导演完成，一个 agent_edit 作业，一次沙箱分配，三次 Codex 请求均完成。
下载 ZIP 内 6 份输入逐字节相符。抠图 92×60，四边留白各 6 像素，3,840 个前景像素，
逐像素通过。脚本问题 0，完成事件 1，媒体生成提交 0，沙箱已回收，测试账号已归档。

10:33 在同一主机核对源提交 `a2c5188` 的 `core/research/` 相关文件与 Git 内容一致。
按 online-reference3 选择的同一 BV、同一第 1 分 P，直接调用源项目
`bilibili._fetch_bilibili_view_detail` 和默认 HTTP 客户端，实测 HTTP 412。
源项目 `analyze.py` 在缺 cid 时先补详情，失败后未进入 playurl 或 videoshot。
外部预览供分析用，不作为用户上传的换角底片。此次仅对照真实获取步骤，没有重发
导演任务，也没有确定来源拒绝的具体原因。RM-V6-LIVE-REFERENCE-001 仍未通过。

### R98 全量批次的隔离夹具修复

按用户要求暂缓 RM-V6-LIVE-REFERENCE-001，保留 1,398 个 ID，拟执行其余 1,397 项。
在 835f1b5 上首次运行扩展套件时，两个旧夹具未构造当前协议要求的前置条件。
RM-REFERENCE-002 现写入本地候选对象与工作区索引，核对新任务原对象、取消及候选释放。
RM-PRESSURE-001 使用同一已确认剧本、生成设置快照和带音频字段的受控报价，检查
准确限额提示、原审批和零提交。RM-RETRY-001 保留首次错误和同轮修正，绑定实际
plan_patch 调用，校验参数及原 turn，无新增审批和媒体作业。

扩展入口按 10 个测试类分进程，逐项输出 unittest 业务成功回执，进程和工具验收仍独立。
本轮 full835-exp3 的 58 项业务断言通过，以上三项及 Milvus 双实例发布共 4 项通过完整验收，
其余 54 项缺少完整过程证据，不能计入通过。首次失败及两次过程补证记录均保留。
修改范围为测试与清单，无线上业务、库表、配额或部署拓扑变更。

### R99 全量回归中的索引切换与缓存故障

`RM-CACHE-SIDE-EFFECTS-005` 首轮在真实隔离 MySQL 中报索引未就绪。夹具模拟切换时遗漏了当前 schema。新版夹具依次检查追平前 pending、追平后旧 schema 仍拒绝就绪、按当前 schema 与分析器切换后同一节点只做一次健康检查并上报 ready。Milvus 健康返回值由夹具控制，这一项仅证明同步器行为。

同套件五条按 selector 独立采集。上报 SQL 故障逐一核对节点、原素材版本、状态顺序和告警次数，检查冷热包字节、校验失败和撤销后的拒绝。仅这五条执行参数和故障预期变化，其他 ID、选择器、线上索引、数据库及 Worker 均未修改。线上冲突需求用例在修改前已结束，清理队列无残留，缺少工具证据仍列待核查。

### R100 角色卡片刷新和后台方案读取

`RM-V4-BROWSER-001` 旧脚本尝试把角色多选卡刷新成画风单选卡，违反同卡类型和选择模式约束。改为同一角色卡换入另一位已绑定角色，实测新图原始字节、旧版本拒绝、用户点击后精确授权、任意类型上传、剧本编辑与再次确认、刷新恢复及跨账号隔离。

第一轮界面断言完成后，复核隔离 API 日志发现方案视图曾返回 14 次 500。根因是夹具只创建了引用，API 读不到原版本描述和共享依赖。现通过真实素材打包与隔离对象存储发布两个角色、平台和共享资源的精确版本。新增后台检查要求方案读取成功，5 次交互受理，只有旧版本 409 与越权 404 两个指定媒体请求遭拒。保存原始服务日志摘要，逐次记录实际工具调用并验证进程退出、无重复轮次、无媒体作业或付费提交。没有改线上卡片约束、素材协议或业务架构。

影响限于此浏览器测试的 Python 编排和 Node 客户端。其余套件未引用这两个入口。线上复用请求号用例的 API 及客户端各记录一次预期的 409，业务断言及清理完成，验收器缺少该故障的正式归因证据，保留失败，不作通过处理。

### R101　按实际账号上限验收拒绝路径，修复视频时长夹具

- 快速连发原用例固定发 3 条，线上单账号对话上限为 10。首轮 3 条均已接收并完成，提前清理被 409 拒绝。逐条核对原请求、回合和媒体任务后完成原会话删除、会话凭证撤销和测试账号归档，保留首次失败记录。
- 仅修改验收路径。按配置最多发 101 条，等待已接收回合结束，逐项核对有序回合、媒体任务、正文与清理结果。缺失附件 404、复用请求号换内容 409、账号超限 429 分别要求唯一 API 完整回执，客户端与 API 的请求号、跟踪号、会话和状态均须一致。429 还要求同一日志中在前的账号限流记录、实际计数和等待提示。无对应记录、重复、断开、错配和其他错误均不豁免。
- 时长用例原模拟回执缺少产物地址，现在为每次调用建立独立任务并生成本地 MP4，校验五档参数和实际时长。该项验证本地适配器，无供应商扣费，不能替代付费真机。三项中一项严格通过，另两项业务成功但缺完整过程证据。验收采集、用户请求与门禁回归 75 项通过。没有改变线上 API、Director、Media Worker、队列、索引或配置。线上复测单独记账。

### R102　分开验证入口限速和账号队列上限

R101 线上首轮已接收 10 条并完成、拒绝第 11 条、媒体任务为零，原会话和账号清理成功。第 6 条在受理前曾收到一次入口限速等待，按回执重试后受理。API 记录了一次 submit.rate 503，严格门禁因多出的限速日志未通过，本轮原始记录保留。测试改为直接读取现有 Gate 的实例配额，保留首次突发，之后每恢复一个提交名额再发一条。入口限速、账号上限、服务端实现和日志判定均未改。85 项自动化回归通过，覆盖配置向下取整、初始连发和发送条数上界。影响范围仅快速连发，复测使用独立账号。

### R103　原生模型结果未知与损坏视频探测

- 本轮本地回归 5 条旧断言把整个诊断字典与单个错误码比较，实际已返回请求是否送出、阶段、已读字节及 HTTP 状态或传输异常类型。改为校验完整原始故障，包括网关拒绝、响应头丢失、慢响应和持续心跳。验证原生 SDK 只发出一次请求，桥接层拒绝再次提交并保留第一次诊断。对应 9 项隔离回归通过。
- 首次损坏视频上传真实触发一次 video_read、一次失败的 video-read 命令、探测失败和导演回调，最终清理成功。旧脚本缺少过程和工具证据，严格判定失败。现在限定该 selector、唯一原会话与轮次、工具调用号、媒体任务、探测返回码与零结果、回调原始关系、回复可理解性及清理，三条预期错误日志逐条绑定。缺失、乱序、重复、其他失败或外部副作用均不能按预期探测失败验收。验收规则与网关回归共 87 条通过。
- 仅测试与验收脚本改动。并发执行的素材导出交付、导演模型生命周期均已退出成功，测试使用隔离资源，线上损坏视频原账号已完成清理，未进行生成。无需修改线上服务、存储协议或配置。

### R104　历史升级和取消边界按当前协议构造前置状态

- 隔离 MySQL 的历史升级测试删除了所有协议标记，原来只执行到研究选择迁移，当前启动检查还需要引用派发、素材选择和设计复核三项转换。按发布顺序实际调用三个转换器，并在转换全部成功后写入对应 ready，保留历史阶段不得启动、原始列指纹、待确认状态过期与已回答状态不变的检查。三个 run 的实际调用也进入验收记录，仅此用例声明了新增操作。
- 取消故障测试的第一阶段模拟结果原来缺少明确视频依据，当前检索策略已正确抑制推测性视频，因而没有进入目标取消路径。补齐阶段一证据后仍由实际调度器、线程池与 SQL 取消检查决定后续路径，必须出现搜索 B、禁止调度详情 A、核实检查次数和外部请求数。独立于真机 B 站原片获取限制。
- 两套共 12 项改后严格通过。仅修改隔离测试和受指定操作名约束的验收钩子，未改变线上迁移、搜索或启动条件。并发的取消恢复、导演质检接续已正常退出，业务成功但仍待补证。

### R105　真实选角确认、导演调用与跨行回执

- 首次复杂方案请求实际返回库内角色选择卡。旧用例发送文字代替卡片选择，未创建方案。原始两轮均已结束，无生成任务，原会话和测试账号已清理。复杂方案及 V4 剧本改走原卡片的 revision 和响应接口，只选择具备预览且唯一匹配的胡桃默认造型，拒绝错误造型、重复或无预览条目，继续验证无意外生成。
- 扩展普通真实用户与 V3 导演测试的过程证据，按会话、原始输入、模型请求、MCP 开始和结束、媒体作业、用户可见结果与清理回执核验。未增加业务工具、线程、队列或外部重试。此前 43 项仅存在同组错误归属歧义的测试已使用单独进程分别重跑，43 项全部严格通过，未修改首次结果。
- 成功且输出完整的 unittest 套件中，重新识别因日志插入而分行的唯一用例名与独立 ok，要求运行总数一致、完整终态、无重名或矛盾状态，保留行号，失败优先。287 项原始记录可定位业务成功，仍须独立满足过程与工具验收。旧报告不回写。检索提示测试的隔离库连接改为显式指定原地址端口，原 selector 严格通过。相关回归 146 项通过。

### R106  真实搜图预览的对象存储响应

线上首轮路径检查在创建账号前拒绝工作树目录。改为线上 DATA 新私有目录后，真实搜图完成，预览 HEAD 返回 200，Range GET 返回 API 约定的 307。旧验收器只接受直接返回内容，在读取对象前失败。已核对原两轮导演和一个媒体作业终态、无生成提交，原账号和会话按正常删除流程完成清理。保留两次失败记录。

仅改 V4 验收客户端。已登录 GET 仅向配置的 HTTPS BOSS 签名地址单独读取一次，不传 Cookie 或鉴权头，不允许再次跳转，保留 45 秒总时限、8 MiB 哨兵、206、原图和匿名拒绝断言。26 项离线回归通过，含伪域、额外跳转及凭证隔离。重新执行原 discovery，独立检查 script。未修改小白服务、API、SQL、Redis、存储协议、鉴权和入口容量，不据此判定十万用户并发或线上验收通过。

### R107  真实媒体生成的逐笔验收

R106 上线后原 discovery 的两次有权预览与匿名拒绝、刷新、选择幂等、文本附件回执及清理均完成。剧本用例的选角、编辑使旧卡失效、确认绑定与无付费授权、清理均完成。两项缺少独立工具路径绑定，仍为待复核。

10 项媒体域验收在原脚本增加可选的逐个日志文件采集。复用已有 V6 采集器和本机 Media Worker 池身份校验，在创建付费任务前打开日志。将每次 Canary.generate 绑定到真实作业、提交开始与受理、SQL 原任务及交付解码，校验目标、唯一审批与任务身份，缺阶段、重提、外部错误或进程切换不放行。保留原报价上限、落盘保护与对账流程。44 项测试通过，含实际临时日志双重采集和移除 job.end 不放行、独立 MySQL 验证。未改业务代码、表、入口、容量和供应商协议，其他普通套件无共享逻辑改动。十万用户并发与付费实际结果单列。

### R108  区分 Media Worker 接续与重复提交

首个真实生图作业完成并解码 2560×1440 图片，原账号会话清理完成。首轮采集要求 job.start 恰好一次，因正常等待后的五次接续而未放行。验收改为严格匹配初次 queued、逐对 await_provider 延后和重新领取，以及唯一 completed 终态。按每个原请求键和云端任务核对唯一提交、受理和完成回执，额外领取、重复提交及乱序均不通过。45 项回归通过。本次仅修正验收器，线上调度、服务契约、SQL、费用及资源容量不变。保留首个付费原始报告做独立回放，不为补证重发付费请求。

### R109  图生视频真实阶段补齐参考图确认

原生图用例独立回放逐段检查了原服务日志偏移、SHA、原任务身份及提交次数，1 次受理、5 次等待接续、1 次完成，独立评审通过，原始待复核报告不覆盖。图生视频首轮因缺少设计确认而在创建视频审批前被正确拒绝。已核对唯一生图任务完成、唯一图片审批已消费、无视频任务、无在途扣费，关闭失败的人工导演轮次并完成原账号清理。两轮各消耗 60 积分。

测试夹具在已核验设计图与视频新报价之间增加精确引用原图的自有用户输入，复用原版本确认和追加消息协议。设计选择和付费授权各自独立，未变动产品入口和运行架构。48 项自动化回归通过，含真实隔离 MySQL、Redis 验证错图、失租、内容变化、消息收尾和确认不授予付费。旧失败记录保留，使用新账号、预算、身份全流程回归。仅 image_then_video 进入新增分支，单图回放另行核验，容量结论保持独立。

### R110 隔离 SQL 测试的逐项执行、故障与恢复凭据

- 仅 8 个入口直接运行时启用，覆盖导演收件箱、交互卡、剧本确认、SQL 分页、扫描预算、往返、调度和 SSE 共 107 项。按方法绑定一次执行、原隔离库驱动调用和同步断言。导入共用夹具不启用。只在未观察到 Agent、工具、外部进程且测试、清理、线程全部结束时出具无工具声明，外层 runner 仍独立验整段输出。跨库恢复还核对原管理连接创建及删除的准确目标库。
- 首轮试验发现采集器覆盖了 SSE 配额命名空间，已保留夹具原值并复测过期回收。补查在线拒绝审计后维护闸门未变、非法改词后剧本版本与同意状态未变。五项注入共十次错误按地点、次数、原因、原作业或准入类别和实测数据绑定；核对原队列、未决请求、终态和无重放，未知错误仍阻断。
- 候选版隔离 MySQL 回归 45+33+29 项，三套一批，全部取得严格回执。采集、保真与 runner 测试 28 项通过。清单仍为 1,398 项，只有五项错误策略变动。生产业务路径、协议、表结构、配置和前端未改，无需迁移或重启。本组结果不证明线上云端可用性或十万用户容量。

### R111 扩展套件与存储错误的独立复核

- 仅为扩展套件独立运行入口采集 54 项的原方法、隔离库语句或本地校验调用、循环回送 HTTP 操作和断言。保留现有 Milvus、工具和授权专用证据。方法返回、清理或调用边界不完整时不出具通过凭据。既有数据库基类与导入方不变。
- 旧损坏测试替换 SHA 后寻址到另一对象，旧记录证实缺失与损坏均命中 404。改为同一地址、同一长度、内容不同，断言 stored_file_corrupt 且损坏文件已删除；恢复原字节后按原引用再次下载比对。另测 404 和 stored_file_missing，禁止残留半文件。真实 HTTP/1.1 循环回送夹具逐响应关闭连接，显式关闭存储客户端，避免异常对象保留连接影响后续观察。
- 核对沙箱准备重试的原作业与重领、Redis 两次通知失败后只保留原消息、过期 SSE 配额回收及不同命名空间计数。11 项模拟故障按实际改列为含故障注入的真实依赖，ID 和 selector 均保留。三项错误按原事件、次数、注入点、字段与恢复断言复核。
- 候选版重跑九个类 57 项，其中 54 项补齐证据、3 项复验现有专用采集。保真、采集与 runner 31 项通过。只改测试与清单构建，未改小白运行时、服务配置、SQL 协议、前端或部署拓扑。局部负载和回送 HTTP 不代表线上对象存储与全量并发能力。

### R112 直接提交视频审查的回执核验

RM-V3-EXACT-AUDIT-001 直接向 Media Worker 提交 video_read。旧验收脚本错误查找 enqueue_user，导致模型完成评审后仍在回执阶段中断。现在逐项核对夹具创建、工作区、原任务提交与交接的已确认记录，并核对原租约、轮次、任务号、唯一完成事件和对应导演回调。普通用户发起的抽帧仍按原用户轮次校验。回复证据改为实际非空文本长度，不记录正文。

审查回调可查素材和询问用户，必须有配对且成功的同轮工具日志。禁止回调再次发起审查或生成。SQL 沿用原索引、作用域及上限，未变更运行服务、队列、数据库结构或配置。离线回归 58 项通过，覆盖原任务错配、缺失交接、未知结果、越权和重复提交。旧失败记录保留，线上重跑另计。

### R113 续拍与 45 秒用例核对实际冻结参数

首次续拍两段原视频均为 1280×720、5.041667 秒，均完成完整解码、供应商原件核对和清理。验收脚本把工作区带缩进的 JSON 文件摘要与 CLI 的实际参数文件摘要比较，导致内部验收失败。按原任务和请求键查归档后，两个冻结文件分别为 101 与 263 字节，摘要均与调用记录一致，实际消耗 600 credits。首次记录保留，不计为运行器通过。

小白的生成输入归档、媒体执行和供应商提交路径不变。仅在两项验收中从原请求归档恢复输入，校验 Take、模型、提示词、工作区参数及实际 CLI 文件摘要。缺少原输入、内容有变、引用重排、身份错配均拒绝。56 项回归通过，包含真实本地归档、CLI 参数文件、进程、SQL 和媒体解码。新夹具的独立复测单列。

### R114 续拍原片只读复验与未提交子镜头恢复

复测中，父镜头生成已完成，脚本调用 selected_take 后拿到的身份摘要不包含输入归档、模型和提交提示词，新增的冻结输入检查因此中止。小白运行时仍使用原来的有界身份摘要。验收脚本验证选中状态、唯一 Take 和身份后，读取同一条完整 Take 对照归档。没有变更运行服务和媒体提交逻辑。57 项回归通过。

已对原父镜头执行只读 observe，归档、供应商原文件、完整解码均验证通过。保留原始失败报告和原会话，按原 job、审批、工作区、父 Take 与子镜头未提交状态核对，恢复仅允许原本未提交的子镜头，不重新生成父镜头。

### R115 续拍真机仅允许原主路由

小白 Tools.approval 在缺少模型快照时重新绑定三条相同路由。供应商键包含路由名，失败时切换可能生成另一请求。真机入口使用实际会话设置编译，报价后检查唯一主路由、模型、时长及批准前工作区。历史夹具仅凭明确的审批前拒绝记录可进入一次受限恢复，详见 V6_REAL_VIDEO_ACCEPTANCE.md。复用现有会话锁和工作区投影，沿用原有界历史查询和审批消费链。没有更改线上执行器、重试、数据库协议、Redis、集群容量或业务服务配置。83 项离线及隔离库检查通过，另对原工作区副本验证了冻结设置、运行身份和范围计算，尚不作为真机通过。

### R116 鉴权、跨实例提交和调度取证

R115 已按原父回执完成续拍。独立核对原父 CLI 请求参数字节、供应商接受行和子引用，父子各一次，第二段完整解码 5.04 秒。后台删除和独立 runner 均通过。这里验收媒体链路，未计作导演接续。

小白六组隔离测试按用例记录执行前后、实际断言和限定数据库 SQL、HTTP 返回码、鉴权入口、子进程及 Agent 工具入口。鉴权前置拒绝要求零 SQL 和具体响应，跨 API 重放要求两个不同的 API 进程、各自完整的启动退出日志和原任务唯一性。未审查调用、跨库、残留线程、故障响应不匹配或收尾失败不签发通过证据。新建测试 Redis 使用独立进程和前缀。35 项守卫测试和 33 项隔离预跑通过。改动仅涉及验收入口，线上业务入口、数据库与 Redis 协议、部署实例和容量预算保持原状，不代表真实十万用户并发。

### R117 验收线程收尾

R116 正式复跑时 33 项业务成功，其中 8 项鉴权证据不完整。部分 TestClient 关闭后工作线程仍在退出，影响本次结束记录和下一项开始记录。保留原日志并在采集器仍有效时最多等两秒，实际仍有线程、超过 64 个待退出线程、钩子被替换或执行异常均拒绝签发证据。36 项守卫通过，含持续存活拒绝与正常退出测试，六组完整隔离预跑均通过。变更仅在测试采集器内，不改线上线程、请求并发或依赖预算。

### R118 后台任务、网关与导演请求的逐项复核

R117 上线复跑 33/33。独占真机 full835-v645a 已通过，原始提交一次，结算 2700 点。成片 1280×720、45.041667 秒、8256856 字节，完整解码成功，清理完成。该用例只验收视频生成，不覆盖音轨。此前 947 条运行器严格通过，另有 1 条按 R108 独立复核，均保留原始记录。

本轮对活动快照、V4 迁移、素材打包和交付、准入审计、沙箱网关和导演模型请求增加有界进程取证。7 组均为隔离真实依赖，严禁凭此宣称线上云端或十万人并发通过。核对实际 SQL 归属、子进程与退出状态、HTTP 顺序、断言及 Agent 入口。27 条故障用例限定事件、原始字段、数量和顺序，附加的测试归属和分类保留原始摘要、空值和缺失字段，可还原并复核。未声明的异常仍由独立运行器拒绝。预跑中还发现取消时子进程可自行退出，因此在受控回环服务阻塞传输，要求观测到原子进程组终止和回收，并核对取消状态、清理与后续准入。44 项守卫和修正后预跑 112/112 通过，44 条故障事件均可按原始字节还原校验。未改变线上 Worker、数据库、配置、队列或资源上限。正式统计以部署后重跑为准。

### R119 导演交给沙箱的原始请求

R118 部署后分 52、39、21 三批复跑，112/112 严格通过，44 条原始故障记录再次还原校验。真实上传编辑 full835-upload1 严格通过，3 次导演调用、5 次沙箱调用，清理队列已处理完。

RM-V3-DIRECTOR-AGENT-001 首轮最终回复成功，但沙箱有一次 execute_python 返回 1，不能据此宣布通过。补充只适用于此项的验证器。准备工作区的 SQL 轮次由有界日志、持久化交接回执和 SQL 身份共同确认并单列。实际用户轮次与媒体回调均要求真实导演起止、唯一原始分派、媒体入队、模型网关请求、沙箱工具逐次结果和顺序、原始执行与回收凭据。保留提交、执行、交付、清理四阶段，增加独立复核并强制 Agent 路径。正常 HTTP 上传继续要求 API 的 202 日志。102 项守卫通过，包括伪交接、重复分派、错误回调和缺失入站请求。只变更测试和清单，不改变小白运行路径。

### R120 沙箱回调身份与外部对账

R119 正式复跑 full835-seed119 观察到真实 WriteError，媒体服务延后观察并接回原沙箱，原任务最终完成且清理成功。该次保留失败。另有测试回调证据把新回调轮次与旧任务写成同轮，现改为回调轮次、来源轮次分别记录，仍须匹配媒体服务原始 turn.enqueued 的三个身份。新增验证连接失败不能随最后成功放行。共 103 项守卫通过。Claude 上传编辑 full835-upload2 已严格通过，导演 3 次、沙箱 12 次，原始输出通过校验、清理完成。

补充供应商限额、受控对账、视觉请求超时、索引迁移 32 项取证。CLI 只认受控本机查询地址和原任务，检查私有临时 HOME 的创建、回收及子进程状态。两条隔离用例真实启动了输入归档进程，核对存储操作、原路径与父 PID，拒绝未识别进程。嵌套终态工具探针仍由原独立清单项执行。48 项守卫和两轮 32 项预跑通过，每轮 10 条故障事件还原核验。以上为隔离依赖验证，未改线上调度、上游调用、并发配置、数据库结构或原有错误规则。

### R121 沙箱分配、回收和进程退出

R120 上线后隔离 32/32 严格通过，10 条故障日志原始摘要一致。full835-seed120 全新执行严格通过，一次原始导演分派、两次沙箱调用，原始回调与清理齐全。保留 seed119 的 WriteError 失败。full835-upload3 真实 Codex 上传编辑通过，3 次导演调用、2 次沙箱调用，交付物和清理完成。

沙箱创建和回收在隔离环境中使用受控 SDK 与本地端点，按原任务核对分配凭据、请求响应、子进程终止和回收。超时要求子进程实际被终止，输出溢出场景还校验进程组清理。两轮各 31/31 预跑通过，补强后 52 项回归通过，25 条原始故障事件摘要逐条一致。不调用付费生成服务，隔离结果单列。

### R122 · 错误透传与真实 503 分因

按 API、导演、媒体、沙箱、训练、语音识别、导出与验收采集链路复查。详见[逐边界复核](ERROR_BOUNDARY_DIAGNOSTICS.md#2026-12-20-错误透传复核)和[沙箱受限证据](SANDBOX_COMMAND_DIAGNOSTICS.md#沙箱工具失败的可定位证据)。两条历史 503 分别为提交和注册速率限制，原字段保留，未改集群预算。建会话和复制仍共用受保护提交入口。三条视频编辑的原过程失败继续保留，明确区分有断言实测值与仅知脚本自报失败。

本轮分组回归 211、17、139 项，补测 31 项均通过，含重叠。重新生成的完整清单逐字节一致。分组回归不计入全量真机通过数。中文音频短、长样本为词句覆盖检查，独立人工质量复核仍待完成。

### R123 空建会话与任务提交分开计数

- 小白 API 先收取一次普通写入。空建只落会话，不创建任务。FastAPI 用同一份校验结果判断非空 copy_from，在查用户和写 SQL 前另扣一次提交令牌，复用请求并发位。复制会排 copy 任务。消息、审批和工作台仍共享提交桶。未增队列、外部调用或进程常驻集合。
- 同一时钟下空建后可连续发五次消息，第六次仍有明确提交限流响应。复制耗尽后空建可成功。拒绝发生在鉴权和 SQL 前。跨实例与重试沿用原 request_id 去重和事务，复制无自动重放。既有取消、租约、执行器退出、迟到回执处理不变。发布和回退见 CAPACITY.md。
- 隔离回归 99 项通过。另用独立 MySQL 和 PID 核验的 Redis 做双 API 提交、状态和鉴权等 22 项预跑，逐项校验原始事件与工具路径。状态依赖和退出登录的 503 按精确错误码、阶段、重试和副作用字段匹配，保留底层错误及 HTTP 结束两份证据。
- R122 隔离容量基线 e4a712789041。十万独立 HTTP 用户在 6.991 秒发起，入口跨度 6.992 秒，受控执行环境，3 个名额，3 个 202、99,997 个 503。首批完成后重新接纳 1 个。非真实供应商吞吐测试。R123 需用新版本独立复跑。

### R124 原沙箱连接、异常摘要与模型请求证据

- R123（67c465e）隔离十万独立 HTTP 用户 1ea4c7ba792b 严格通过。发起跨度 6.993 秒，入口跨度 6.992 秒，无传输错误。受控三席，3 个 202、99,997 个 503，完成后补入 1 个，清理后无活跃标记。API 峰值 PSS 143.2 MiB，Redis 6.3 MiB，Nginx 113.2 MiB。线上实际账号快速发送 10 个 202、1 个账号上限 429，逐条仅完成一次，无媒体任务，清理完成。此项验证接入和周转，不代表云端供应商吞吐。
- RM-SANDBOX-TOOLS-001 严格通过。002 原视频完成、脚本问题为零，原沙箱观察出现两次写请求头时 TLS EOF，保留严格失败。原始日志中两次 sandbox.step.failed 及两次 job.deferred 重新经过采集器，四条均保留 sandbox_connection_failed、sandbox_connection、WriteError。没有因此修改原回执或补报通过。
- 仅在 Media Worker 启动处控制 SDK 空闲连接保留，3 秒替代 SDK 的 300 秒默认值。固定版本 SDK 实际 TCP 测试中连续请求复用，空闲 3.25 秒后新建，四次请求共两条连接。不能由此断定对端中断原因。重试仍在原执行期限内检查原租约、取消、原分配及启动标记，不新增线程、重发工具或另建任务。
- 隔离 MySQL 性能预跑以独立 Redis、真实领取和 SSE 记录核验结果。模型传输用例逐一核验数据库、原始 HTTP 请求与进程，模型上游为受控回执。摘要只保留白名单诊断字段。故障事件按不同事件分别判断，拒绝混用字段和错误次数。发布与回滚见 ERROR_BOUNDARY_DIAGNOSTICS.md。

### R125 分轨测量和成片读回

- RM-SANDBOX-TOOLS-002 第二次独立任务没有 TLS 错误。回读原产物发现视频 48 帧、4.000 秒，音频 3.989 秒。保留失败。未确认编码命令导致短缺的确切环节。之前 edit_kit.probe 只给出容器 4.000 秒，无法直接发现该问题。
- 小白沿用 Media Worker 下发的 helper、三种剪辑 Harness 同一策略和已有错误投影，补齐首音轨与视频轨的起点、时长。要求精确时长时按轨核验、按内容检查声音并保留原失败，未修改四秒验收阈值。新增字段不改变已下发的执行、取消、修订、租约和原交付事务。
- 两份留存产物分别回读出 4.000 和 3.989 秒音轨。真实 FFmpeg 生成等长、短音轨、延迟、无音轨及损坏文件，连同 SDK 安全边界、恢复和任务契约共 126 项测试通过。原先 87 项模型和沙箱故障回归在 4eb6635 上严格通过，117 条故障原文哈希一致。

### R126 命令失败与文本转数字错误透传

- RM-SANDBOX-TOOLS-002 第三次独立执行已回读 4 秒音轨，但有两个失败工具调用。x264 拒绝 High Profile 与无损组合，脚本把子进程标准错误打印到了标准输出。另一次 ValueError 发生在第 6 行，脚本尝试将带逗号文本转换为浮点数。完整验收仍失败，后续成功不抵消原始错误。
- 小白三种 Harness 的共同提示补充编码参数兼容性与结构化探测；共享 script_failure 投影、原任务 issue 和过程采集器复用同一安全字段。精确特征从两路受限输出判定；冲突回退，原输出和转换内容不进入公开提示。真实本地编码器拒绝、双流、脱敏、乱序回调、取消与过期租约纳入回归。未改变 Media Worker 调度或资源预算。

### R127 MCP 子进程和逐帧验收的过程证据

在独立目录执行 8 条真实 MCP 子进程用例和 3 条 FFmpeg 用例，11 条严格通过，相关回归 50 项通过。MCP 对照输入序号、回包、活动记录和 issues，核实缺参未执行、超时后下一次实际执行一次、启动失败状态未知等路径。真实编码后直接校验同一份视频，其中两条分别在第 0、23 帧注入错误颜色，只允许对应的颜色拒绝各一次。既有业务判据和 ID 保留，云端剪辑仍需独立验收。

本轮仅修改验收代码、规范和清单。回复限 32 条，事件使用原调用标识及采集摘要。未修改服务进程、API、数据库、队列、容量配置或供应商调用。发布前检查无在途任务，备份并执行兼容检查与 Nginx 检查，发布后校验版本、配置和服务存活，回滚时成组恢复清单和采集脚本。

### R128 网关结算与后续请求的竞态

DeepSeek 新的独立视频复测发生 HTTP 409，原请求对账为 6 次全部完成，生成供应商提交 0 次。保留失败记录，不重发原任务。线上缺少拒绝瞬间的原行快照，不能仅凭事后结果认定唯一原因。隔离 HTTP 与 MySQL 复现客户端看到 message_stop 时原行为 started；旧版本断言失败。修复后终止帧前结算，重复摘要仍拒绝，不同请求可直接继续。独立回归 47 项通过，网关生命周期、实际传输、MCP 与视频逐帧严格验收共 27 项通过。容量、超时、退出、取消、迟到结算和回滚见 [网关生命周期](MODEL_REQUEST_LIFECYCLE.md)。

### R129 真实桥接故障与原生 SDK 的重发保护

R128 已部署，服务检查正常，部署后 27 条严格复测通过。新建独立 DeepSeek 视频编辑任务，8 次工具调用，严格通过，没有再次出现 409。原 409 任务对账、归档和后台删除均已完成，不覆盖旧记录。

8 条桥接及 1 条原生 DeepSeek SDK 复测在隔离环境严格通过，另有 48 项相关回归通过。原生 SDK 使用已安装的进程与真实本地 HTTP，验证原路由、409、请求次数和进程回收。桥接验证断头、慢响应、持续心跳、诊断写入失败、连接满载与正常后续调用。重试判定专项在 Harness 边界注入失败，覆盖三类结果，不能用于证明云端可用。均不发真实付费请求。仅更新验收，不改变服务、入口、预算、队列或存储协议。部署按原清单检查无在途、备份、兼容、Nginx、同步后验证服务，回退成组恢复测试与清单。

### R130 脚本失败、SSE 限流和视频回读

Claude 独立剪辑复测在自写核验脚本第 132 行将分列后的空文本传给 float，原始诊断为 ValueError。原任务产物通过独立回读，20 次模型请求已结算，22 次工具调用含 1 次失败。归档该次失败，不判严格通过。新增可选实际解码帧数、像素格式和音频采样率，统一空字段诊断。没有改测试视频、用户要求、产物判定、模型重试或提交预算。

20 条隔离严格验收覆盖历史脚本真实子进程、回滚、并发提交、回放、清理和 SSE 拒绝。相关回归分组 64、45 项通过，分别记录，未并入正式计数。受影响服务和回滚见 [沙箱诊断](SANDBOX_COMMAND_DIAGNOSTICS.md)。

### R131 沙箱准入、运行环境与附件传输

- R130（0347b75）已发布，回归 148 项、正式验收 31 项通过。RM-VIDEO-EDIT-002 使用 Claude 重跑，24 次模型请求完成，23 次工具调用，沙箱回收，未提交生成任务，过程与业务双通过。
- 针对沙箱准入、运行环境、附件传输与资源清单补齐逐例调用与断言。校验失败必须对应实际拒绝点，附件版本不符时核验 412 和零交付，空文件按 HEAD 回执验证。进程退出时允许 /proc 已消失，读取到的存活进程仍判失败。
- 隔离预验收 21 项通过，回归 66 项通过，包含 6 次进程退出竞态回归。只变更测试和验收规范，不调整线上限额与运行时。

### R132 过程失败归因与剪辑回读

- R131（5f86e57）正式复测 21/21。Codex 视频剪辑复测原始成片经下载核实视频 4 秒、12 fps、音频 4 秒且先 880 Hz 后 440 Hz，但中途有两次脚本断言失败，严格验收仍记失败。原始受限回执记录 duration_sec 期望 4 实测 7.917、color_range 期望 tv 实测缺失。不能仅从断言推定生成脚本的具体故障位置。
- 补齐媒体探测字段和有限枚举在失败工具日志中的证据，保留原始调用与行号。三种 Harness 统一要求每段音视频独立调整时间戳、按解码内容核验，区分可选标记和用户明确要求的属性。验收指标、原始日志和既有失败状态均保留。
- API、导演、媒体 Worker 共用的 CLI 运行和权限失败日志关联同一 Failure；导演原生失败保留终态未知，私有记录写入异常单独定位，不改变原错误或发起重试。9 项故障注入隔离验收通过，回归两组 107 和 97 项通过。

### R133 计划并发、预览和剪辑片段

- R132（8f98690）发布后 9 项 CLI 和导演故障验收通过。数据库专项 five_authority_and_projection_sets 通过。Codex 视频编辑新一轮最终交付 48 帧，脚本首轮报告实测 95 帧，过程仍判失败，未覆盖原记录。
- 发现原预检把媒体任务占用当作输入错误，编译后的同一占用又会被报成工作区变化。保持原锁与校验顺序，区分媒体占用、工作区变化和无效参数；原请求重复时保持非参数错误的机器码与阶段。审批、预览和后期计划分别验证 SQL 归属、工具调用、原子发布、权限拒绝、撤销与无重复提交。
- 在现有 Media Worker 下发的 edit_kit 中提供原速分段拼接滤镜，三种 Harness 共用。用真实 FFmpeg 校验单段、两段、三段及无效参数，不放宽最终下载验收。24 项隔离验收、176 项回归通过。

### R134 分段重排的 FFmpeg 版本差异与过程证据

R133（80c710a）上线后专项 24 项严格通过，另有 176 项回归。Codex video3d 中途仍有目标 48 帧实测 95 帧的失败，最后成片正确，原记录仍判失败。没有保留用户生成脚本，以下是同症状的最小复现，不能反推该次完整命令。

同一 8 秒测试片重排成 4 秒且在 concat 后加 fps=12 时，FFmpeg 5.1.9 实测 95 帧、7.917 秒，音轨 4 秒，6.1.1 实测 48 帧。小白沿用 Media Worker 下发的 edit_kit 和三套沙箱共同指令，先转帧率再分段，保留原分段音频、逐轨探测及内容检查。两个版本均恢复 48 帧与 4 秒。5.1.9 实跑 18 项，6.1.1 环境回归 129 项，原生 DS 另按独立配置运行。隔离验收的观察器、取消和收件箱 14 项均取得完整过程证据。原生 DS 使用实际进程和本地模型替身，不算线上模型测试。

线上 story1 分镜业务完成，六次模型请求完成，无媒体任务。采集窗口出现另一会话的 GET 401，导致未归属错误和未检查断言，保留原报告和会话，不算严格通过。

### R135 追加消息与模型请求同时失去回执

R134（0268a08）发布后 14 项严格通过，Codex video3e 真机独立复测也已严格通过，保留 video3d 的失败。随后用隔离 MySQL、Redis、实际原生 DS 与回环模型核对追加过程。原先模型账本的未决状态会覆盖触发中断的追加故障。小白在原导演收件箱、原执行异常处理和原租约查询中保留两个事实，未增加派发服务，取消及失租约仍由原事务裁决。只读原模型记录，绝不重新发起请求。

本批隔离专项 39 项，覆盖 12 路追加、故障后原身份、异常回执、迟到确认、模型账本、进程退出、取消和恢复。测试使用受控断连固定无终态的故障窗口，先前另有一次模型已完成但送达失败的采样，不能把该次当作模型未完成。跨线程只为原会话绑定测试作用域，保留原始行摘要。12 路是功能并发验收，不能替代十万用户压测。

### R136 索引和缓存验收的错误归属

R135 ca4947b 正式专项 39 项严格通过，另有 86 项回归通过。本轮使用真实 Milvus SDK、隔离 gRPC 和 SQLite 文件，14 项严格通过，另有 44 项验收器回归。实际请求绑定本次唯一集合和别名。保留 SDK 的完整有界异常记录及摘要，分别核对 1600 后单次创建、原别名单次切换、其他错误或超时无写入。核对迭代器读取、异常哈希、父进程超时及 SIGKILL 后 RPC 关闭。SQLite 核对计数器迁移、投影缺失时的触发器拒绝、回滚和重启。只改验收，无新增线上查询、配置或索引操作，未切换或删除生产集合。

### R137 从剧本语音指令到成片审听范围

f335806 发布后验证 9 个服务、三个导演实例同容量设置、1187 份文件和前端 17 个资源及首页。最初部署检查在服务账号下读不到完整触发器元信息，已回退并在维护账号下重新核验。发布前的生成任务自行完成，只有一个供应商请求和对应回执。真实编剧首稿、按指定句修订两项均严格通过，留存原任务，不复发。

小白仍由计划编译、原执行器、后期合成和读片模块承担相应能力。本轮只加验收。20 项隔离专项及 45 项回归通过。对真实子进程核对直接调用函数、原 run、保存的审片和合片条数、无重复副作用，核对台词和字幕分离、修订后的声音要求、禁音和参考音频校验、请求时长与选中 Take。真实 FFmpeg 验证音轨与抽帧。审片模型、转写与供应商响应为受控夹具，不计作云端实拍。无需改运行服务、数据或配置。

### R138 编剧交接中的明确约束

上轮 d10e24f 上线，音频、时长与选片等 20 项严格通过，另有 45 项回归通过。原片解析和追问通过。编剧转分镜首测未通过，首轮导演将左右角色递接关系概括为互相借伞，编剧初稿写反，导演主动修订导致版本提前推进。保留失败证据。

源 a2c5188 的 experiments/video-agent/pi-extension/tools-planning.ts 在 brief 提示 must_keep、must_avoid 与 locked_dialogue。小白编剧内核和宿主已有相应上下文，但导演注册工具只声明对象。补全 dsh-worker/tools.py 的字段说明和 director.md 的委派要求，保留编剧原有版本、预算、纠错和未知结果保护。不新增进程、模型请求、队列或存储。工具和提示词仍在 24 KiB 与 12 KiB 内。隔离回归 90 项、真实依赖编剧生命周期和工具 16 项通过。自然语言约束仍依赖模型执行，实机交接须单独验证。

### R139 原任务回查和分布式故障验收

a0ba386 上线后核对编剧实际输入，首轮保留了递接方向和静默结尾，初稿与按用户要求修订版本正确。后续分镜模型明确以 length 结束，原操作仅一条，未得到完整稿。工具交接失败后查询原操作曾误用编号。独立分镜第二次立项完成，但有一次顶层参数不合约，保留失败。另一个定妆图真机用例已完成生成、抽帧和选择，全程严格通过。

源 a2c5188 的 storyboard_director.py 单次上限 16,384 token。小白保持该默认值，分镜交接提示要求按原稿引用输出紧凑 JSON。导演工具标明 brief 和 context 的用法，未知顶层参数报位置和允许字段，不记录未知字段内容。DSH 编剧、分镜操作已预留时，失败提示保留原任务编号和修订。模型请求编号与任务编号分开，已结束但输出不完整时阻断自动重发，保留原错误并等待用户决定。未增模型请求、任务、外部调用或队列。取消、租约失效、并发修改、迟到回执仍受原租约与版本保护。

分布式故障 15 项用独立进程、数据库和节点目录核验，供应商走受控本机 HTTP，非付费端到端。分镜工具 11 项逐条分进程，避免分段冲突注入被误归给另外 9 项。连同编剧工具 7 项共 33 项隔离预跑通过，原证据保留。编剧转分镜及独立分镜两个端到端用例仍须上线后新会话复核，不能用受控依赖代替。

### R140 诊断、进度和预览的过程证据

R139 的 8922753 已发布。修订、分镜和分布式故障组正式重跑 33 项严格通过。writer3c 在独立会话中完成两轮编剧和分镜，首次 plan_init 因出现未确认角色被拒，纠正后业务完成。原失败保留，未记为严格通过，不能以最后一次工具成功覆盖第一次失败。

本轮补测 4 项供应商关单与恢复、1 项 Milvus SDK 故障留证、5 项任务进度、1 项认证下载与 2 项预览策略。分别验证原 SQL 事务及重入、失败记录与连接、实际函数调用与用户消息、回环请求与响应字节、Nginx 与 Chromium 的真实策略断言和非法来源拒绝。依赖中使用隔离数据库、回环服务和受控外部媒体，不等同付费全链路。隔离 13 项严格通过，另 138 项回归通过。本轮仅增加测试取证与清单，未引入线上请求、状态、队列或容量变化。

### R141 分镜角色与立项绑定

9562d3c 上线后 13 项取证复验严格通过。story3 的独立分镜在首次 plan_init 被拒，present_slots 未匹配立项绑定，后来修订也不能消除原失败。与 writer3c 方向相反，编剧转分镜的立项不能加入原稿之外的角色。检查源 a2c5188 的 storyboard_director.py，源保留逐镜 present_slots，小白 DSH 只取摘要再按原修订注入，原摘要未列出槽位，不能依赖导演猜测。

在原分镜 view 中，独立分镜按首现顺序返回去重槽位，编剧转分镜从宿主快照列出须显式绑定素材的原槽位，隐藏令牌，不推断授权。原文角色和场景由 plan_slots 恢复，既有素材、重名、版本、取消、租约、确认和迟到回执校验不变。超限不返回不完整名单。无数据库、队列、模型调用或外部写入变化。最初提示超过导演和工具预算，已精简，未提高阈值。138 项回归通过，原失败独立留存，需在新会话中复核两条路径。

### R142 界面测试原始调用与错误回执

4ec22d4 已上线，分镜及编剧工具组 24 项正式复验均通过。编剧转分镜 writer3d 和独立分镜 story4 在各自新会话严格通过，均只执行一次分镜操作。之前失败原件保留。designvideo1 通过实际定妆图到视频链路，图片、视频各一条已完成供应商记录。

界面测试原先部分只有退出状态或最终断言。沿用前端真实脚本，原场景逐项输出调用始末、请求方向、写入次数和身份核对摘要。普通会话、首次消息和等待重试另在 Chromium 运行 backend.js，校验一次空建、503 和 429 后原消息及附件、请求编号、等待下限和取消。保留原 Node VM 抖动测试。确认卡核对真实请求的两个不同目标和失效卡保留。导出用例对照逆序任务列表和原请求。此处使用受控接口，无真实后端容量或供应商声明。94 项回归通过。

### R143 素材导出等待期间的重复唤醒

1a087a9 的界面组首次正式回归 17 项通过，7 项因导出 429 后的任务卡等待超时未执行完。原版本另一次测试 7 项通过，不能据此排除时序缺陷。用真实 Chromium 在首次 429 等待期间每 350 毫秒触发一次 focus，固定随后抖动的随机值。原版在限时内未显示任务，新版同一用例与其余 6 项通过。该复现说明旧逻辑会延期，首次超时没有逐次唤醒记录，不能证明触发因素完全相同。

小白独立素材馆页面隐藏时暂停，恢复时仍沿用原提交及原查询期限，不重新计算随机等待。保持原请求号、分页、离线暂停、手动刷新、单次提交互斥和服务端幂等。无新增轮询、接口、队列或数据库改动。108 项离线回归通过。

### R144 原生沙箱执行与真机素材

7248bc3 首次入口脚本生成出错，已核对回滚后的提交、文件和入口，改用新目录重新发布。17 个资源和首页、9 个服务、1191 份文件一致，26 项浏览器及预览策略复验严格通过。没有改 API 限流或生成额度。

原生 Harness 用例在受控本地模型下记录实际 MCP 请求编号、操作、返回码与启动/结束活动，先拒绝无效参数，随后 Python、Bash 各执行一次，原文件为 PB。只允许一次对应注入的 script_arguments_invalid，隔离验收通过。128 项回归通过。模板真机验收将手势和双人舞角色切换为项目已有的大肥鱼，保留分镜、前景、画幅和付费校验，另一角色和改主意用例仍使用豆包。该替换不验证被替换角色的适配效果。

### R145 重启后记忆与浏览器真机证据

e16092a 已核验 1191 份文件和 9 个服务，原生沙箱严格通过。交付路径在 7248bc3 的独立会话完整通过，图片、视频各一次，合成完成，16 次 MCP 调用均可核对。累计 1367 项严格通过。

旧重启用例从两轮合并文本寻找暗号，可能误用第一轮。改为校验三个进程实例均更换、两轮 API 准入与完成记录、第二轮独立的导演消息、无额外工具和媒体任务。浏览器在删除前用原始 turn_id 查终态，对比刷新前后助手答复，原始请求、会话撤销、清理和模型日志一起核对。原浏览器结果业务成功但过程待复核，保留。离线测试初次发现模拟界面缺少查轮次接口，补齐后 173 项通过，未降低真机要求。

### R146 旧拍摄、V3 适配器与 V4 回执

0dbc3d6 部署核验 1191 份文件及 9 个服务。DSH 三个实例更换后第二轮独立回答、浏览器刷新恢复原消息、选中素材导出均严格通过。选中 5 项归档 20,326,138 字节，浏览器另一次导出 17,262,312 字节，两份归档均核对完整摘要和交付。

原拍摄矩阵仅有业务结果。现在对照批准范围、单次调用、原供应商任务、等待、视频流与清理。改口与重启另验原任务状态，沙箱按修订核对工具起止、真实模型请求和交付文本。V3 十个阶段分别保留工具调用，去除视频解析 create 已不接收的 title，用 FFprobe 与实际文件大小核对沙箱报告。未改小白服务分工或队列。

V4 旧脚本卡过期的 409、两次匿名预览的 401 只按完整请求证据确认。检索上游的两次无效响应保留为异常，不计入预期拒绝。上述脚本及相关入口回归通过 312 项，原交付和恢复两份视频日志只读核验通过，均不替代本轮的正式真机执行。

### R147 线上 B 站专栏检索的验证提示

V4 原来的两条异常均在专栏搜索的 result 解析阶段，HTTP 200、101 字节、data 为对象、缺少 result。另用同机原调用方法独立只读复现，返回业务码 0，data 中只有 v_voucher 字段。原日志没有保留正文，不推断两次历史回包的具体内容。

小白 Media Worker 原检索 CLI 为视频与专栏两种搜索识别该类响应，保留其他来源的结果并提示需要验证，阻止同一检索上下文继续请求该来源，原步骤、资源上限与统一审批链路不变。该结果没有列入线上预期故障。只在本机受控 HTTP 测试中加入两条故障注入。68 项回归和隔离 runner 3 项通过。

重核固定源提交的 110 个文件、394 个函数条目和所有目标入口，更新 40 处行号。其中 144 项语法树相同，另核对 23 处阶段分支。分拆、内联和同名适配的行为证据见 R01 起各节。全量台账中 383 个追源 ID 逐一匹配原选择器、正式结果、退出码与证据摘要，批次和版本见[逐项记录](SOURCE_TODOS_ACCEPTANCE.md)。

### R148 全量导出与发布前复验

在 `0dbc3d6` 的 `exportall1` 中，原请求重放后只有一项导出，5,326 个包逐项核对原版本、大小与 SHA-256。整包 27,352,494,072 字节，转存后独立下载全包，再以 SHA-256 和长度核对。旧链接返回 302、新链接直连、HEAD、历史恢复、本机副本回收与测试清理均通过。正式验收 `RM-EXPORT-LIVE-002` 过程与工具证据通过。选取导出的浏览器验证另见 R145。

R146、R147 合并回归 329 项通过，隔离真机入口三项再次通过。未将受控异常注入计作外部在线验证。

### R149 付费拍摄的成片与参考视频

`89b6d6e` 推送后部署核对 1,199 个文件和九个服务，通过三项复验。手势和海水两个模板、上传重拍及单镜拍摄均严格通过。真实三镜批量和重复确认两个入口分别产生三个、一个原供应商任务，均已完成并清理。最初严格验收失败。按任务前缀遍历时，误把同任务的静音参考视频一起计入成片数。保留原失败、原预算冻结和原报告。

从只读数据库和私有回执逐条核对原镜头、请求、供应商任务、版本、文件、大小、SHA-256 及已落盘探测结果，三镜对应三段成片，重复确认对应一段。独立复核不替代正式验收。矩阵与模板统一按原任务结果匹配文件，拒绝缺失、重复、异任务、错镜头、错版本或技术检测失败的结果。330 项回归通过。本次不改变产品交付或资产可见性。

### R150 真实付费复验及共享日志中的 401

`55917ce` 部署后，三镜批量与重复确认的独立复验均严格通过。批量以三个供应商任务交付三段成片，重复两次确认返回同一个任务并只生成一次。受理后取消、重启、改口也均严格通过。原始台账保留失败，不抵销已预留预算。

三镜逐次拍摄和剪辑重启各自的采集窗口分别出现一次和两次 GET 401，均来自同一个其他会话的缺失会话凭据请求，API 记录完整响应。未将其列入允许的异常，两项均未通过。独立对账中三条原生成任务均已完成并清理，剪辑重启只分配一次沙箱且已回收，工具和模型请求可从原日志及清理后只读账本对应。后者缺少清理前落盘的 SQL 快照，不能补记通过。

本轮把剪辑 SQL 采证前移到会话清理前，先独占写入原快照，未归属错误仍令验收失败。补充验收错误原因，报告区分原始过程异常、日志不全与业务回执不匹配。331 项回归通过。

### R151 解析与检索共享工作区的进程缓存

`adapters1` 前八步业务完成。线上检索给出三个候选及部分来源验证或拒绝的提示，不能当成全部来源可用。第九步上传视频解析的模型工作已完成，发布被 `media_workspace_path_forbidden` 阻断。原清单 25 项，保留草稿 29 项。只读对照复现唯一越界变更为 ONNX Runtime 在 `home/.cache` 生成的设备标识。按原清单保留同名旧引用后重验，四项业务变更都在原允许目录。未回填历史结果、未重放模型请求。全组不计通过。

在原 ObjectStore.snapshot 的扫描上限和符号链接校验后、摘要及上传前排除 owner_exec 的 XDG 缓存子树。覆盖 DSH 和 Media 的可迁移会话快照，不变更普通对象快照、工作区写集、合并冲突策略或已有引用。372 项回归含九项隔离数据库并发、取消与恢复检查通过。

### R152 检索与其他阶段独立复验

`5755c21` 部署后 1,199 个文件、九个服务及 23 项工作区入口检查通过。V4 剧本原卡片冲突的独立复验已有正式通过记录。`adapters2` 完成十步业务和清理，上传视频的解析发布、沙箱报告与实测尺寸和字节数均核对成功。但检索中出现八次 B 站详情 HTTP 412 及一次额外验证，无在线候选；另有两条 401。正式记录为检索失败，其余九项待核。

保留默认十步，增加独立九步复验入口。原公共检索用例仍保留原始失败。另批不发该请求，也不为其提供回执。三个媒体作业的身份、每步工具路径和原始日志仍须校验。

### R153 外部检索反馈的浏览器验收

九步独立复验已经通过。外部检索受限另走真实导演、检索及回调链路，追加检查线上已发布的原作业卡。页面必须给出影响范围、可行的下一步，与原始返回一致。单独记录用户反馈验收，保留原十步中外部来源的实际结果。

### R154 用户提示与可用候选

线上独立会话真实调用一次 reference_discover 和一次 ask_user，媒体回调后给出三个视频候选。Chromium 验证 334 × 84 像素的提示可见，任务号及文字摘要匹配，导演解释了可选或跳过。外部日志保留搜索额外验证一次、详情 412 四次。原过程检查按未声明错误拒绝。用户可见性与外部可用性分开判定。

任务卡旧提示中“未能获取该来源的搜索结果”易与仍有候选冲突。改为说明部分搜索请求未能返回结果，并分别引导选择视频、查看图片、提供链接或上传。保留真实原因和原回执。修改限于检索子进程的结果文案，API、DSH、历史和前端透传，无新增远端调用、SQL、重试或队列。366 项回归通过。

### R155 提示与浏览器清理

30f9ec6 上线后检索相关 30 项严格通过。线上另测真实 B 站检索，0 条视频、1 张参考图，页面显示额外验证、仍可看图、链接、上传或补充版本，原文字摘要匹配。导演说明视频未取得、不可断言不存在，并给出确认或跳过。外部访问仍受限。原始过程未通过，含一条清理竞态，原图首个请求 307，滚动后同一图片的重复 GET 比删除完成晚约 11 毫秒，返回 404。验收脚本改为关闭页面前有界等待原会话媒体请求结束且安静一秒，检查其 HTTP 异常。不会屏蔽 404，也不更改产品鉴权、删除或缓存行为。

### R156 直接检查导演的换批回调

浏览器复测检索受阻仍有三个视频的情况。可见区域 334 × 63，11 次媒体响应无 HTTP 错误。原日志摘要一致，一次 reference_discover、一次 ask_user，全部四次 412 来自该作业的 B 站详情请求，零重试。卡片和导演都说明结果可能不全，可从候选中选择、给链接或上传。用户提示通过，公共来源受限，保留原流程错误。

V4 真机搜图的第二批候选已到，原卡 revision 2 却变为 superseded，另建 revision 1 卡。回调原始载荷已有 interaction_refresh，原工具缺少必需的原卡关联时进入了普通建卡路径。禁止改用另一张卡通过验收。修复只在 DSH 工具入口及配套提示，先核对本轮交接、类型、版本和搜索组，仍由 shared.interactions.create 锁内裁决。没有新增 SQL、请求、全局缓存、入口额度或模型重试，最多核对两个候选组。原 API、Media Worker、持久化与队列协议保持不变。

隔离验证覆盖省略与冲突编号、原组替换、旧版本、取消、过期、失租、重复和迟到回调。提示文本和工具定义经精简后保持在原 12 KiB 和 24 KiB 上限内。355 项回归与 7 项绑定、协议专项有重合，分别通过。

### R157 换批冲突提示与预览夹具复用

上线复验已在原卡完成版本 2 的选择、自定义上传和读取。两次来源验证受限均显示了可操作的提示。首次刷新发卡出现参数冲突，导演纠正后完成，按过程失败保留。旧错误无法区分四个字段。DSH 提示列明不可改变的字段，工具仅回传冲突字段名和原卡参数来源。入口、回调、事务、并发及工具调用次数上限不变。按 R156 同步发布和回滚导演服务。

扩展回归暴露素材馆 12 项复用预览建卡时缺少采集方法。分离共享业务动作和各入口采集器，覆盖素材馆、设计审阅、音色、预览和浏览器入口。隔离环境关联 27 项全部通过，保留原失败记录。夹具无需服务部署，回滚时同步恢复调用方及预览方法。

### R158 线上换批与外部检索的用户反馈

`d123f79` 独立复验 V4。七轮中六次工具调用均成功，按顺序为 image_search、ask_user、image_search、ask_user、ask_user、read_file。原卡 revision 2 已回答，重复选择只生效一次，自定义文本附件读回。没有参数纠错。两次匿名请求原会话的预览各收到一次预期的 401，拒绝原因均为 session_missing。除此之外只观测到两次检索来源验证限制。浏览器记录 18 次媒体响应，两个提示区域均为 334 × 63，用户能读到“B 站要求额外验证，部分搜索请求未能返回结果”，知道仍可查看参考图、给链接、上传或补充作品名及版本。清理完成。业务步骤成功，原采集器仍因来源错误拒绝，外层执行失败。保留原记录。

| 全量 ID | 正式判定和额外核对 |
| --- | --- |
| RM-V4-LIVE-DISCOVERY-001 | 严格失败。上述两次提示均经浏览器按作业核对，用户反馈通过 |
| RM-ADAPTER-REFERENCE-DISCOVER-001 | 严格失败。原采集包含 8 次外部 412、1 次额外验证和其他会话的两次 401。其他九个适配器步骤已独立严格通过。提示改动后的两轮独立浏览器复验分别得到仅参考图、三个可选视频。部分结果、原因及下一步可见，用户反馈通过，不能消除原 401。见 R152–156 |
| RM-V6-LIVE-REFERENCE-001 | 原片获取前置请求返回 412，同机源项目也复现。按约定未纳入本轮执行，未验证原片下载及后续分析。上传视频的三项线上测试单列，不能替代外部原片 |

外部检索的反馈口径仅用于不可避免的外部限制。补测未增加用例总数，未改写正式结果，也没有把服务内部错误、未知 401 或证据缺失归为来源问题。

### R159 剪辑重启与单图生成

剪辑重启前两轮均保留原始失败，先核对旧作业终态、沙箱回收及清理。独立会话 editrestart3 在工具执行中重启，原任务完成，分配一次沙箱，预期交付文字一致。清理前 SQL 快照、过程记录和工具回执通过，清理结束。

单图原业务成功，首次过程证据不全，原记录未计通过。先复核原作业的九份文件摘要、终态与清理，再以新的独立会话 n1b 验证。蓝色陶瓷花瓶的单图预留 60 credits，1 个作业、1 份供应商回执、1 件产物。预算终态核验及清理通过。两次复验均未重放未决请求。

全量 308 批、649 次套件执行。2,960 条用例批次记录中，1,871 条通过、538 条待核、386 条在已启动套件中未执行、165 条失败。709 个最终通过的 ID 曾有非通过记录。按 ID 取最后一条正式记录，未按最好成绩计数。原始日志、凭据、会话和媒体均不进 Git。公开表只提供批次、版本、时间、计数、判定和摘要等核对字段。过程错误数含已核验的预期故障，工具事件数不等于供应商扣费次数。

`suite_diff_from_head` 仅比较执行版本和结案代码的用例入口文件，不能证明所有依赖相同。41 项入口文件有后续修改，涉及用户流程 12、V3 阶段 10、生成域 9、付费矩阵 6、V3 导演 3、V4 剧本 1。回查覆盖采集与重启取证、检索提示、报价后工作区校验、原任务与 Take 身份核对、沙箱回执和浏览器补测。保留各自版本的判定，未把早期付费回执改签为最终版本。无入口文件差异的其余 1,356 项同样按原提交解释。

### R160 版本复查和容量边界

目标代码为 `d123f7968eff653e2e9c4025eb5cb5ac97dfcc91`，已推送并部署。收尾提交只更新报告。对应 Git 对象前缀为主库结构 `e8dc78f5`、素材库结构 `4432ed22`、配置示例 `887656e4`、真机清单 `8ab95b19`。迁移及恢复演练见[迁移记录](SOURCE_TODOS_MIGRATION.md)。不可变前端为 `/data3/wujing02/updream-video-ds-public/frontend-7248bc3f1c0596dee2eacf131d2f0eb3067dcf60-b`。已核对 1,203 个文件、首页和 17 个静态资源，健康、限额和准入均 HTTP 200，匿名会话查询 401。核查 1 个 API、3 个导演、2 个媒体、2 个索引和 1 个网关进程，同类实例 XIAOBAI、E2B、UPDREAM 及 DEEPSEEK 前缀的环境变量无差异。

追源之后的主要修正仍在既有边界内。空建会话只取普通写入额度，复制才额外消耗提交额度。原两条 503 分别是提交和注册速率限制，用户错误按真实阶段传递，见 R122–124。检索反馈、局部换批、素材引用、工作区缓存、Director 与 Media Worker 重启的证据和恢复方式见 R138–159。未增加常驻服务或新线程池。

隔离负载复测为 R124 的十万独立 HTTP 用户到达。6.993 秒内发起，3 个准入任务完成，99,997 个因容量受限返回 503，释放后再接纳 1 个，传输错误为零。这验证了该配置下的准入、拒绝和恢复。未验证十万任务全部完成、真实供应商同等吞吐或长期无内存增长。模板真机使用项目现有的大肥鱼与豆包，原替换角色不在验证范围内。中文音频用例覆盖识别及词句，人工听感质量单列。

## M01–M16 完整验收台账（早期工作范围，当前结果见文首）

回查此前过程证据还发现 design-review-native-inbox.log 的 SDK 输出管道未关闭警告。
不能因7项业务测试通过就忽略：已在真实固定版本原生进程复现，并由 Runtime.start
安装每 client 的原读线程关闭适配。四次退出 FD 均回到5，读异常／启动中断／不抢关
活跃读线程及原生并行、取消、恢复、12会话追加均验证；最终日志无 ResourceWarning。
原内存单测夹具补齐 memories 并增加释放断言。完整证据及初次失败见
[资源回查](MEMORY_LIFECYCLE.md#2026-12-19-harness-输出管道回查修复前设计)；M15整项
仍须完成其他新增对象／账本的清理、容量与线上验收。

以下是尚需逐行为补齐的全范围台账，**不是逐项通过表**。每项关闭时必须增加源函数
和目标函数级映射及证据；“已实现部分”和“存在专项测试”不改变当前未完成状态。

用户2026-12-19再次明确：已批准迁移范围内的能力差异必须补实现，不能以写入报告
替代交付。以下余项均为必须闭合的工作，不是默认接受的降级；只有用户已确认的架构
差异（例如独立付费授权）可以保留。逐项回查此前“部分实现/差异/待补”记录，发现
遗漏时补实现和恢复证据。编剧编辑须覆盖源的标题、方向、亮点、台词增删、说话人
及表达方式；只改词不能记为已完成。

| 能力 | 小白承载及主要落点 | 最终复核仍需闭合 |
| --- | --- | --- |
| M01 编剧 | DSH：`scriptwriter.py`；共享：`scriptwriters.py`；core 剧本协议／校验／上下文 | 纯剧本、澄清、改稿、确定性编辑、转拍、准确版本、未知请求恢复和真实导演触发 |
| M02 分镜交接 | DSH `storyboard.py`；`shared/storyboards.py`；core handoff／compiler | 动作／对白无损、准确源版本、冻结设置、模型时长约束、历史任务转换及所有入口 |
| M03 创作确认 | `shared/script_confirmation.py`、`interactions.py`、`generation_scope.py`；API／前端卡片 | 长稿完整呈现、旧卡、人物绑定、继承等价、修订失效及独立图片／视频／post 授权 |
| M04 视频解析 | Media editing 类：`video_analysis_job.py`；共享解析任务与操作 | create/get/query/refine/cancel、准备与证据、真实长视频、归档失败只回收原响应、跨 Worker 接续 |
| M05 受控并行 | `shared/media.py`、`media_workspace.py`；原调度器／投影 | 仅允许的任务对、写入集合并、冲突、原版本、取消兄弟、旧任务转换、真实 CLI 并发；排队／执行中任务对阻止计划修改、CLI 后才到达的任务阻止发布、取消后冷 Worker 正常修改，两项统一验收已通过，完整并行 CLI 恢复矩阵仍待完成 |
| M06 模型／Profile | `api/agent_settings.py`；共享设置／策略／生成快照；前端设置 | 全部消费者、角色草稿、旧生成数据转换、开关关闭与原任务恢复、真实供应商能力 |
| M07 流式进度 | `agent_stream.py`、`child_progress.py`、原传输与账本、SSE | 四链路组件接线、限频／合并、超时／取消、终帧与最终状态分离已有28项边界、25项工具及1项真实上传CLI证据；另修复阶段时钟跨任务／修订串用，18项 SQL／工具及真实 Chromium 最新采样恢复、原生图进度回归通过，见[进度专项](SOURCE_TODOS_PROGRESS.md)；完整浏览器重连、真实模型、整体容量与线上验收待完成 |
| M08 工作记忆 | DSH 上下文／Relay；core storyboard_digest | R01–R06 所有缺口、历史图片／上下文折叠、摘要边界及新增 SQL／资源容量 |
| M09 核心编排适配 | core orchestration／execution／research → DS 控制面 | 每个源拆分函数的实际去向；raw_prompt／确认对白／画风身份／引用编译，不遗漏原质量规则 |
| M10 生成质量与约束 | core 编译／执行、共享 provider／scope／DAG | 时长、画幅、定妆、提示词、依赖及模型能力在所有入口一致；付费旁路与旧任务身份 |
| M11 混合检索 | Indexer／Milvus；共享 encoder／training／results | R07 余项、增删改、全量水位／切换／追增量／清理、首次上线、原游标与故障恢复 |
| M12 素材与模板 | `shared/materials.py`／material_v3／同步；API／素材馆 | R08、描述／筛选／预览／示例、准确版本、源删除与原件保留；离线干净克隆与严格逐包校验专项已验证，见[素材复核](SOURCE_TODOS_MATERIALS.md) |
| M13 后期／交付 | core post_assemble／video_read／edit_kit；post_audio／ASR／Media 交付 | 字幕、真实音轨、时长、L0、原成片恢复、独立 post 确认、自动衔接差异及真实成片验收 |
| M14 GUI | 原 `frontend/`、历史、交互／设置 API | 编剧分页、强人物确认、旧卡、草稿、进度与刷新／重连；浏览器及不可变静态发布 |
| M15 生命周期 | 会话删除、对象盘点、缓存／临时文件和新任务清理 | 新表／新对象逐项纳入、派生引用保留、终态与未知请求、无界资源反查；已验证长稿两版本／原回执／完整分页字节在原软删除及盘点后保留；已修复删除父会话后媒体发布和清单预算绕过，研究媒体相关29项通过，见下方证据与[研究媒体契约](SOURCE_TODOS_MEDIA.md) |
| M16 发布与总验收 | 迁移、启动检查、备份恢复、测试 manifest、部署脚本 | 84 专项／其中 10 无 Mock E2E 的准确台账、全量回归、实际十万到达同负载对照、最终双向 review、提交推送、部署与线上结果 |

### R61 新增场景反查

以 da121b8 的 1048 个原 ID 逐项与本次清单比对，原 ID 未丢失。新增 333 个 ID，
其中 19 项在旧套件注册时漏标 source_todos，包括模型中继、分镜、对象读取上限、
供应商回执、字幕版式和视频审核。已补进首轮筛选并增加登记检查，其中视频审核
六项明确标记为受控供应商回执。现有首轮集合共 366 项，含新增 333 项和相关原
33 项，10 项无 Mock 单独执行。初始 84 项是能力规划，不能按执行用例数量等同销项。
以下分批结果按各次实际版本和范围记录。

## 早期批次及最终报告要求

以下记录早期分批验收范围，后续复核与部署见 R67–R76。

首轮统一 manifest 登记 37 个专项套件的 267 个依赖场景及五个浏览器场景，保留原
Case ID；当时总数 1330（含既有套件另外增加的十项方法）。逐项按过程证据判定。
首轮 271 项记录在 `todos-stage1-acceptance.json`，50 项通过、48 项待复核、173 项未识别出完整执行结果。随后补入同路径替换字幕场景，各次复跑单列，未累加计数。
尚缺逐例过程证据的 SQL／CLI 场景仍不能按普通 unittest 成功自动放行。两个新增
浏览器场景已通过统一有界采集，2 passed、0 needs_review，私有报告
`todos-browser-acceptance.json`；它们使用受控 HTTP，不充当 84 个专项中十项
无 Mock 端到端的替代物。新增图片规格五项依赖与一项浏览器验收：首轮统一记录四项通过、一个遗漏预期 CLI 拒绝退出证据导致失败、浏览器未执行；补足准确故障声明和显式错误断言后，仅重跑失败项及未运行浏览器，两项通过、0 needs_review。原日志保留，未将首轮失败改写为通过。

M15 长稿保留专项为 `check_writer_pages.WriterPages` 中
`test_deleted_conversation_preserves_writer_versions_receipts_and_full_page_bytes`：
实际 Tools／CLI、隔离 SQL、本地不可变对象和原删除消费者，模型明确受控。35 场长稿
生成后确定性修改得到第二版本，删除前后以存储盘点和摘要核验原分页包及原操作对象，
原模型账本 completed 保留，迟到工具调用被 LeaseLost 拒绝且无新事件。
首次测试误用账本不存在的 turn_id，改为原 request_id 后 1/1 通过（5.146 秒），
日志 `source-todos-retention-final.log` 无资源警告；测试人工 seed 租约的收尾不冒充
真实导演完整生命周期。其余对象和完整容量验收仍未完成。

- 完整逐能力结论表与证据索引；检查范围内每一文件的每一相关行为都有去向，
  复用／不迁源运行实现的理由明确，未改依赖和反向目标审查有记录。
- 缺口全部销项或有明确的用户决定；不能静默取消能力、以更小范围计完成或将
  未跑的场景改成通过。当前阻断项未销项，尚不能按整体验收合格合并。
- 最终源 commit、目标 commit、目标审查快照、配置与数据库版本；审查后改动
  必须补做受影响复核，不能用旧工作树测试为新提交背书。
- 真实测试分层、首次失败与修复复验、源码到实际工具路径、资源与副作用证据，
  十万到达基线／候选对照及剩余限制。日志缺失和截断明确列出。
- GitHub 提交／推送结果、确切部署 commit、同类实例实际配置、不可变前端位置、
  迁移／恢复和线上任务／成片验收。线上验证是最后一环，不以服务 active 替代。
