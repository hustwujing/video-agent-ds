# 媒体参数能力与部分匹配

2026-12-22，离线对照基线 `d7a1ba7`。运行入口只接受[可售目录](direct-offers.md)中的规格。可售范围见[直连发布](README.md)。API 和导演工具须先取得当前用户、会话和角色的授权目录。模型选择、报价、确认、任务执行和恢复仍遵循[路线与准入协议](../../docs/standards/13-media-providers.md)。候选能力不能改变执行器或授权状态。

## 调用契约

- [capabilities(role, model, *, route=None, offer=None)](../../shared/media_capabilities.py) 每次返回独立、可 JSON 序列化的字典。`role` 取 `image` 或 `video`，`model` 使用 [generation_profiles](../../shared/generation_profiles.py) 的准确键。API 和导演按授权传 offer，只展示已定价的完整组合。无 offer 的缺省规则仅用于本地计划与离线对照。显式候选路线用于内部协议验证，须与模型、角色同时匹配。未登记或错配返回 `known=false`，禁止回退。
- [validate(role, model, requirements, *, route=None, offer=None)](../../shared/media_validation.py) 仅核对给出的字段，供推荐时部分匹配。空字典仅用于无条件选型。校验和预估入口须另行要求至少一项规格。返回 `valid`、`issues` 和 `unverified`。单条问题含 `code`、`message`、`field`、`actual`、`limit`。未知键、非法枚举原文、任意对象不回显。数值仅回显 JSON 安全整数。类型错误不做隐式转换。
- 先取 `limits` 字段范围，再叠加 `mode_limits` 的当前模式限制，最后按 `conditions` 的条件覆盖。枚举按 `choices` 精确匹配，数值区间包含两端。缺少字段表示当前不支持该参数。`max=null` 表示尚无可靠上限，`unverified` 列出须再核实的字段。匹配结果只说明已知限制未冲突。原始素材与最终文本要在执行前独立预检。

以下为本地计划字段及旧配置对照，仅用于理解编译边界。拟售规格还须精确匹配[直连实测范围](#直连实测范围)。

| 参数 | 约束与证据 |
| --- | --- |
| `mode` | 本地计划视频用文生视频、原片视觉换角、多图配干声重拍、定妆图生视频。无视频输入能力时不提供原片换角。图片按无参考或带参考分为 `text_to_image`、`edit_image` |
| `duration_sec` | 视频正整数秒，模型范围来自 `duration_mode`。换角有独立上限时使用更窄范围。自动时长不接受指定秒数。原始历史计划可有小数，不用本规则重写 |
| `aspect_ratio`、`resolution` | 本地计划视频取配置画幅与[确认卡](../../shared/generation_settings.py)同档分辨率。忽略线上协议大小写映射，不静默升降档。若没有对应的精确档位，返回空选项，保留 `resolution_map` 供核对 |
| `quality` | 本地计划按[图片设置](../../experiments/video-agent/core/design_settings.py)取五种画幅和 1K、2K、4K。仅 `supports_quality` 的模型接受 medium、high，沿用各模型默认值 |
| `enable_audio` | 视频布尔值，表示计划生成声音的选项。参考音频、保留原声及最终音轨验收是独立约束 |
| `reference_images`、`reference_videos`、`reference_audios` | 非负整数件数。文生模式为零。视频使用模型上限，并按[操作覆盖表](../../experiments/video-agent/overlays/adapter_overrides.json)和[编译逻辑](../../experiments/video-agent/core/orchestrator.py)核对有声换角、静音编辑和图视频混用。图片参考上限未登记，不推定与其他路线相同 |
| `prompt_length` | 正整数字符数，禁止提交提示词正文。本地计划视频按模型记录校验。本地计划图片和 paiwo-v7 尚无明确上限。候选适配器本地只收 1 至 4096 字符，上游最大值待测 |

## 直连实测范围

显式候选只匹配下表对应的成功样本。每组输入须同时满足 `samples` 中同一行，不能拼接多例的模式、分辨率和画幅。候选无默认取值，状态均为 `needs_review`。参考图片内容、归属、类型、字节等由提交前的独立检查覆盖。负例与限流样本保留在原记录。

| 角色与本地计划模型 | 候选路线 | 已验证请求子集 |
| --- | --- | --- |
| image / gpt-image-2 | openai-image | [G1.1–5](openai-image.md) 低质量单图。文生 1024x1024、1344x576、1024x640、3840x2160，编辑仅单张参考输出 1024x1024 |
| image / seedream-5.0-pro | ark-image | [A1](ark.md) 文生方图 960x960、2048x2048，编辑仅单张参考输出 2048x2048，省略质量 |
| video / sed2 | ark-video | [A2-T1](ark.md) 4 秒，另有 [A2-I 与 A2-IA](ark-reference-probe.md) 图片参考 |
| video / happywan | happywan | [H1-T1](happywan.md) 2 秒，另有 [H1-D1 与 H1-D2](happywan-reference-probe.md) 原片参考 |
| video / paiwo-v7 | pixverse-v7 | [PVT1](pixverse-v7.md) 3 秒 |

上述三个文生视频样本均为 `text_to_video`、480p、16:9、静音、无参考。实物时长和像素可能与计划不同。禁止将候选的已测子集套到本地计划模型，或从相同名称推导用户可用性。其余组合按[探测清单](../../docs/checklists/model-probing.md)补验。

## 回归与恢复

在仓库根目录运行 `python3 -m unittest discover -s tests -p 'test_media_capabilities.py'`。再分别运行 `test_generation_settings.py` 和 `test_direct_media_adapters.py`。检查本地计划 33 个配置、15 个候选成功样本、模式交集、数值边界、非法输入、脱敏与返回对象隔离。无新增业务 API 请求或付费探测。

两个模块仅依赖进程内公开静态配置。单次最多 10 个需求字段、5 个候选样本行，每次按一个角色和模型查询。无数据库、Redis、文件、外部服务、锁或队列访问。API 和导演读取策略的事务由调用层负责，按既有入口限额执行。失租、取消、回滚和重复读取不产生请求或账务，已受理任务仍按原身份恢复。发布与回退须一起核对调用层、能力表和适配器版本，禁止将旧请求转到候选路线。未做十万用户并发验证。

指定精确候选路线时返回[七项执行能力](../../docs/standards/13-media-providers.md#直连执行协议与用户进度)。两条图片路线为 sync，三条视频路线为 async 且仅开启原任务查询。五条都只报告阶段。禁止把候选配置套到同名本地计划模型，或在缺少原任务号时改用新建请求探测。

[视频参考](direct-video.md)在 reference_profiles 下按 image_to_video 和 reference_to_video 分别公开画面原件及可选音频规格。仅公开已选组合中有的用途，声音用途为参考。按 samples 整行核对，条件不足以唯一报价时返回 required。
