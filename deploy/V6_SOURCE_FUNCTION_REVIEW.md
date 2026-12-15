# V6 源函数最终差异复核

固定源 `80c7105c79b6a9b68cd95278413183d276d0e36d` 相对基线 `a52a3db0ad79e167b90c4afa1b42e69d6abe7988`，对照 DS `f68588ab704cfde7794726a27850d3401b47cdb6`。本次完成源码逐项审查；没有调用生产写接口、外部付费服务或修改产品实现。它补全[前次余项复核](V6_REMAINING_REVIEW.md)的源码绑定，不是上线或真实云验收完成声明。

14 个 core 模块共 128 个有变化的顶层函数／类：43 个与源 AST 相同、58 个作 DS 适配、26 个源符号有明确替代落点、1 个函数本体保留基线但调用已优化。每项记录源／DS AST 摘要、DS 文件摘要、准确落点、结论及依赖文件摘要。三个发生变化的类进一步核对类内方法：`LocalCatalogProvider.search`、`BilibiliOpusArtProvider.search` 为适配，`SiteGuidedWebImageProvider.search` 与源相同；没有把未展开的整个类计作逐方法通过。

私有逐项记录为 `.data/source-migration/v6-final-source-audit/review.json`；同目录保留 base/source/DS 函数正文、两侧差异和生成记录。数字是审查导航，不是测试通过率。前次 44／57 变为 43／58 的原因是 `_finalize_preview_sheet` 后续将源裸 `ref_id` 改成 `research_ref:<ref_id>`，与持久选择卡准确点击契约一致；不是功能回退。

## 五个重点领域

| 领域 | 源变化与当前准确落点 | 结论和边界 |
|---|---|---|
| 网络搜索 | `image_search` 的主体词提取、相关性匹配、域推断、候选评分与站点引导；`media_crawler` 的 WBI、视频／专栏／图片搜索；`web_research` 的 scoped 搜索、候选预取与 canonical followup | 核心相关性算法保留。DS `SearchPool` 约束候选、并发、下载字节与取消；模型调用进入 `discovery_models` 原请求账本，未知结果不转成空结果再换模型。联系图使用有界 Linux FFmpeg。视频令牌与 SQL 选择卡保持同一协议。外站命中率及真实云检索效果仍按[搜索专项](V6_SEARCH.md)验收。 |
| 角色画风 | `loader.load_character_pack` 的 V2 `style_variants`／主视图；`orchestrator` 的 `_infer_research_visual_domain`、`_resolve_run_target_visual_domain`、`_make_research_image_character`、`_resolve_slot_character_flexible` | 三个画风推断／研究角色构造函数与源 AST 相同；先确定目标画风再绑定角色，显式 variant／locked view 保留。目录索引只在精确素材视图建立一次；旧 V1 自动归一化不迁入运行期。`load_all_characters` 虽与基线同体，其调用不再逐角色重扫全目录；未因此宣称大目录性能认证。 |
| 定妆与参考确认 | 源 Pi 的确认集与 source_refs 保护，由 `research_selection.require_plan/require_design`、`Tools.plan` 的准备／编译后／提交前检查及持久选择卡替代 | 准确候选、原会话／job／模态／选择版本必须匹配；角色参考不能在定妆时丢失或换标签绕过。纯算法的跨画风警告继续保留，但不能代替 SQL 授权。既有[选择与来源专项](V6_RESEARCH_SELECTION.md)提供真实隔离 SQL／过程证据。 |
| 槽位与长镜头编译 | `init_run_plan`、`_apply_patch_stage_in_memory`、`shot_compiler.recompile_shot/build_qc_rubric`；源 staging／blocking／beats、路由别名与对白估时 | typed layer 明确区分角色、道具、场景；道具不计人物数、不造口型，参考名来自实际绑定。2–45 秒、空间与节拍字段保留；无对白协议不默认填台词。模板既有镜头按准确 ID 修订；自由创作整批替换由宿主验证任务／版本后执行，不把未知模板镜头映射按位置猜补。原 Take、paid 身份和 consumed 历史保留，改输入失效旧确认。详见[模板](V6_TEMPLATES.md)与[分镜修订](V6_STORYBOARD_REVISION.md)。 |
| 长片拆解 | `_plan_video_segments`、`_slice_asr_for_window`、`_build_decomposition_prompt`、`_merge_segment_decompositions` 与源 AST 相同；`_default_vlm_decompose/_decompose_single_clip/analyze_confirmed_reference` 作 DS 适配 | 分段与合并算法保留；段数受原 job 模型总预算和期限限制，单段持久请求、有限并发，失败不以部分分段冒充完整分解。只有尚未形成可用网格时可以选择视频输入；已发送后 unknown／解析失败不换模型。ASR 缺失明确记录，不能宣称已听取音频。真实长片内容质量与供应商行为不由静态复核证明。 |

## 其余源码差异与替代

`executor` 的五个未同名 helper 分别由 `shared.provider`／`generation_receipts` 的原请求恢复，以及 `video_read.generation_tech_fields` 的 L0／完成字段替代。图片并发、视频依赖波次、接续与停止新提交使用 DS 原事务、租约、费用恢复和取消围栏；没有复制 source 本地 JSON 作为付费权威。该部分结合[原 executor／CLI 三方复核](V6_SQL_REVIEW.md)核对当前绑定，并非仅由 AST 分类推断正确。

`storyboard_director` 的本地 session、直连网关与递归调用由 `shared.storyboards`／`dsh-worker/storyboard.py` 的 task、revision、不可变对象及原模型账本替代，纯协议保留 create／reply／revise／get 和产物结构。`gate_resolver` 的选项组装拆到有界媒体解析与 `shared.interactions`；不迁入按角色名字猜令牌的授权路径。前次已明确的卡片 `primary_view_desc` 和 `display_layout` 呈现差异仍保留说明，不宣称 UI 与 source 完全一致。

`media_ops` 的图像透明度、最小边与尾帧算法保持源实现，上传继续使用 DS 原项目和确定性素材名对账。`post_assemble` 的字幕说话人清洗、静音检测、响度策略保留；DS 增加当前 Take／音频引用验证、Linux 真实文字烧录及技术检查。`video_read` 的默认不自动审片规则保留；显式定向审片经[持久审片请求专项](V6_VIDEO_REVIEW_REQUESTS.md)收敛为原 job 单次请求，未知结果不换模型，非法语义回答不制造通过。

## 完成范围与剩余门槛

本轮 128 项源码差异已给出逐项结论，五个重点领域没有发现新的确定漏迁或需改产品代码的阻断。旧总表“逐函数差异审查尚未结束”应更新为“逐项源码审查完成；真实云／生产发布证据按专项门槛继续”，不能缩写成“全部验收通过”。

本轮只运行源码／归档绑定、清单完整性和文档规范检查，不重跑已冻结产品测试。既有失败记录和逐 selector 的 business／process 判定不变；没有 hook 的旧测试仍不能升级成过程通过。真实云搜索、三种 harness 的真实剪辑任务、尚缺的远端内部过程证据，以及生产停写迁移与发布后验证，继续由[总迁移计划](V6_SOURCE_MIGRATION.md)和各专项记录决定。源码函数数量、隔离 SQL 历史数据量及配置上限均不是十万用户并发证据。
