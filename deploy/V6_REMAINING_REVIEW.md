# V6 源能力余项复核

本次为固定源 `80c7105c79b6a9b68cd95278413183d276d0e36d` 相对已迁基线 `a52a3db0ad79e167b90c4afa1b42e69d6abe7988` 的只读三方复核；DS 工作树仍由各模块协作修改，本报告不是上线完成声明。

本报告初次记录14个 core 模块的128个有变更顶层函数/类：44个 AST 与源相同、57个有 DS 适配、26个源符号由其他 DS 模块替代、1个 `load_all_characters` 本体仍与旧基线一致。该历史导航保存在 `v6-remaining-functions.json`，不是逐项通过证明。随后已完成绑定 DS `f68588a` 的[最终逐函数复核](V6_SOURCE_FUNCTION_REVIEW.md)：43个与源相同、58个适配、26个明确替代、1个通过被调用方优化；三个变化类的具体方法另外展开。数量变化来自研究视频令牌的已验收前缀修正。128项静态结论已补全，真实云与生产发布门槛仍见下表和专项；不得把导航数字当能力通过率。

| 源功能 | DS 实际落点与复核结果 | 尚需完成或不可宣称的范围 |
|---|---|---|
| 分镜 create/reply/revise/get、图片上下文、准确产物注入 | `shared/storyboards.py`、`dsh-worker/storyboard.py`、核心分镜协议与 `Tools.plan`；原 JSON session/直连网关/递归反问不迁入 | 真实 create/revise 与原结果重放已做；真实澄清 reply、自主主导演选工具及远端内部日志仍缺证据 |
| 分镜注入与修订 | 自由创作完整替换；模板/融合精确既有 shot_id patch 已补齐，保留未涉及镜头和原片/segment/槽位关系 | 源没有跨模板新增镜头→原片映射协议，不将这种未有能力判为漏迁；未知 ID 拒绝，不复制源静默过滤及位置猜测，详见下文 |
| executor 未同名迁入的五个 helper | 原请求恢复由 provider/generation_receipts 控制，L0 由 generation_tech 处理；波次使用共享取消围栏 | 原 task/attempt/Take 不得换身份；真实供应商接续与45秒长段仍待验。此前 UUID 和 execution_mode 漏项已经修复，不重复列为缺失 |
| 并行检索、候选、下载、长片四段 | `SearchPool` 有界并行、持久模型账本和四段总预算，原身份 unknown 不换路由 | 发现候选裸令牌与点击授权不一致，已统一 `research_ref:<id>` 并新增实际 SQL 点击准入回归；外站与云搜索实效尚待验 |
| 搜索参考确认与角色图生图保护 | 源 Pi `index.ts:1486` 在未确认图片组/视频时阻止 plan_init，`:1527` 在已确认角色参考存在而定妆 source_refs 为空时阻止纯文生图 | 已由 `research_selection_groups/candidates` 与 `media.finish/interactions.respond/Tools.plan` 同事务硬围栏补齐；准确job/modality/token、选择/跳过/刷新、原lease/revision及角色source_refs均验收。隔离业务/过程证据见 V6_RESEARCH_SELECTION；生产旧卡迁移、停写备份与正式发布仍未执行 |
| loader 单次目录索引 | DS `@lru_cache(maxsize=1) _character_directory_index` 已替代源扫描优化，精确素材版本继续约束；不能仅凭旧 `load_all_characters` 函数体判断漏迁 | 不恢复源 V1 自动归一化或可变全库猜测。此轮未做大目录性能认证 |
| 音频/字幕/Whisper | 后期静音保护和说话人前缀已迁；Linux 固定离线 large-v3-turbo，原清洗保留；保守VAD和默认配置期限已完成真实公共入口回归 | 原长样本首窗口误识别已通过有界对照改善，但专名/尾句和首句时间戳仍有误差；详见 V6_ASR，不能将进程成功当内容正确 |
| 角色/视频卡片、素材栏、修改要求 | DS 持久卡片、授权媒体、前端布局和试听；不引入 Node/Pi 第二控制面 | 源显式 display_layout 由 DS 令牌/类型推导；角色名猜 token 不迁入。专用元数据 primary_view_desc 不作为单独卡片字段，目前依赖 label/subtitle，属于呈现差异，非媒体能力缺失证明 |
| 23模板及历史 | 严格编译、不可变 SQL 发布、旧包归档与回执迁移由专项脚本提供 | 生产停写快照/恢复演练、实际历史形状、原付费身份完整性和发布后索引一致性仍是发布 blocker；隔离22发布/1归档不能替代生产迁移 |

源 Pi 的进程内确认集合、任务集合、自动阶段工具切换以及结果裁剪不能覆盖 DS SQL 授权、队列、原请求账本和服务端输出边界。上述参考选择围栏已按DS持久协议实现并验证；仍须在生产停写迁移准确旧事实、失效旧待用卡后才能正式启用，不能将隔离通过冒充上线完成。

剩余发布证据按 [总迁移计划](V6_SOURCE_MIGRATION.md)、[真实分镜验收](V6_STORYBOARD_REAL_ACCEPTANCE.md)、[搜索](V6_SEARCH.md)、[ASR](V6_ASR.md)、[模板迁移](V6_TEMPLATES.md) 和 [过程验收](V6_PROCESS_ACCEPTANCE.md) 分别核对。特别保留原失败日志、旧待用授权及取消后已受理 sibling 的原身份，不用修复回归覆盖原失败。容量验证须引用实际负载报告；上述函数计数、SQL数据量或本地推理均不是十万用户证明。

## 源分镜 scope 的代码复核

固定源 `80c7105c79b6a9b68cd95278413183d276d0e36d` 的精确落点（归档路径 `.data/source-migration/source/experiments/video-agent/`）：

- `core/storyboard_director.py:1–16` 的 A2A 声明只是 `staging_bible/script_doc/script_shots` 无损交接。`:337/:440–450` 仅按 `has_source_clips` 保留 `requires_source_video` 布尔值，没有 source_clip、segment 或旧镜头映射字段。提示词 `prompts/storyboard_director.md:98/:113` 要求有本地切片才能声明原片，但也没有映射协议。
- `core/orchestrator.py:2735–2747` 先加载产物；`:2802–2823` 的 blend 初始化只传 `script_doc`；`:2840–2861` 的 free_create 分支才传 `script_shots/staging_bible/storyboard_task_id`；普通模板仍用模板镜头，`:3996` 仅初始化概要。不能根据入口总注释宣称模板和融合初始化已支持产物整批替换。
- `core/orchestrator.py:6593–6666` 的 script 修订无 blueprint 限制，故模板/融合**支持既有镜头修订**。先构造原 `shot_map`，产物有 shot_id 时按其匹配；缺 ID 才按原位置猜测，超出原集合会被过滤。`:6668` 起逐个更新原 shot，没有替换整个 video_shots 集合；`:6719` 的 source_clip 判断与 `:6770` 的原 generation_mode 路由继续使用旧映射。源不支持通过这条路径新增、删除、重排镜头并重新分配原片。

DS 补齐实际存在的既有镜头修订能力，保留其产品范围，替换不安全的静默过滤/位置猜测：每项必须准确既有 ID，错误包含当前有界允许 ID；原片映射与角色改绑只能通过各自明确操作。自由创作整批替换是另一个已明确验收的 DS 能力。此前把“模板完整替换被拒绝”泛称漏迁的判断已纠正。
