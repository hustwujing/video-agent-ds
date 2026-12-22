# 多供应商生成与选模

图片和视频生成只走[直连](providers/direct-cutover.md)。API、导演和统一媒体 Worker 启动时加载同一版[目录和售价](providers/direct-offers.md)，仅媒体 Worker 持有供应商执行凭据。当前五条候选已受控探测，四条有保留配置，均未开放生产报价。目录缺失或全未定价时可售集为空，不受理生成审批和新单。方案编写、本地素材绑定和独立后期合片不授予生成权限。

## 当前入口与开放范围

1. 可售集取角色政策、部署登记与正式授权的交集。用户可分别选择图片和视频模型，供应商随模型显示。同一模型有多条独立授权的兼容路线时可[明确选择供应商](providers/direct-provider-selection.md)，未指定时沿用协议原供应商。已保存选择失效时标明不可用，不能静默改选。
2. 导演从当前会话取得方案、选定目标和已授权素材。请求确认时如模型改变，先刷新计划再核价。每项必须匹配已验收且定价的完整规格。路线、参数、版本或原件变更须重新报价确认。
3. 用户确认后由宿主核对原审批，按[批次协议](providers/direct-admission.md)同时提交冻结、审批消费与媒体入队。Worker 只认原快照和绑定。未核实取消能力的路线在受理后告知无法取消并继续回收。按有效交付核销，最终未交付的供应商成本由平台承担。
4. 真实收费仍需逐路线通过[供应商接入](../docs/checklists/provider-integration.md)和[积分故障矩阵](../docs/checklists/credit-fault-recovery.md)。未接入可比较的效果和延迟指标，不承诺质量排序或最快供应商。

## 编码前恢复矩阵

| 边界与事实 | 约束与恢复 |
| --- | --- |
| API 只读查询 | 普通 GET 准入、owner + conversation 复核，拒绝跨账号。服务端限制角色、字段、数量及返回条数。重复读取无状态变更。 |
| MCP 只读查询 | 沿用原 input/turn、lease 和取消检查，无独立队列与外部请求。失租和取消立即停止。失败、退出或断线可读新快照，不恢复为执行授权。 |
| 目录下架或选择过期 | 显式返回需重选，旧单走原身份恢复。未授权模型不能探查详情。审批前复核策略版本、选项和内容。 |
| 缺价、参数不匹配、运行指标未知 | 按项说明调整方式，缺价不报零，未验证组合不作为已验收能力。没有可比数据就说明排名依据。 |
| 估算与正式确认 | 估算无订单、无承诺、无冻结。只认原审批下的服务端重算，禁止以推荐、预算或自然语言付费。 |
| 已发请求失联、回滚与迟到结果 | 按[外部副作用矩阵](../docs/checklists/task-extension.md#外部副作用与恢复矩阵)只核原单。终态跟随原路线和版本。已解冻禁止补扣，不按日志重放。 |

所有异常按[分层错误](../docs/ERROR_CONTRACTS.md#图片和视频生成的分层错误)走受控日志、授权 Agent 回执及公开提示。原始身份和敏感输入不进入公开目录。

## 本批交付与调用方式

五项只读查询不访问供应商，不写任务或账本。当前可售集为空时，列表不展示探测路线，指定不可用模型会被拒绝。下例仅演示参数格式。

| MCP 名称 | 共享实现 | 调用结果 |
| --- | --- | --- |
| media_list_models | [授权目录](../shared/media_catalog.py) | 返回当前角色可选模型、默认值、当前选择与修订号 |
| media_get_capabilities | [能力表](../shared/media_capabilities.py) | 返回模式、字段、组合限制及未探明的边界 |
| media_validate | [规格校验](../shared/media_validation.py) | 只检查给出的字段，列出问题、范围及未验证项 |
| media_estimate_cost | [费用预览](../shared/media_quote.py) | 按同一可售组合的正式价格估算，同规格逐项累计 |
| media_recommend_models | [推荐排序](../shared/media_recommendation.py) | 先按授权、参数、可用性与总预算筛选，最多返回 5 个候选和 5 个排除原因，另报总数 |

两个入口调用同一份[查询逻辑](../shared/media_planning.py)。[导演工具](../dsh-worker/media_tools.py)只接收参数，身份来自当前输入、租约与轮次。[HTTP 接口](../api/media_models.py)沿用会话登录。路径为 GET /api/conversations/{cid}/media-models/{operation}，operation 取工具名去掉 media_ 的部分。下例只读，调用者已登录且可访问该会话。

```http
GET /api/conversations/{cid}/media-models/recommend_models?role=video&duration_sec=4&resolution=480p&count=1&budget=300&preference=economy
```

对应 MCP 工具 media_recommend_models 的参数如下。

```json
{"role":"video","requirements":{"duration_sec":4,"resolution":"480p"},"count":1,"budget":"300","preference":"economy"}
```

- role 为 image 或 video。model 只用于已授权模型。查询清单不传 model。估算和校验至少提供一项[支持的规格](providers/media-capabilities.md)。只传提示词长度、参考数量等结构化字段，不传正文、地址和凭证。HTTP 查询最多 2048 字节、15 个键，不可重复。count 默认 1，受 GENERATION_SCOPE_TARGET_LIMIT 限制。预算用非负积分字符串，最多四位小数。
- 用户显式指定或会话固定了模型时，推荐只核对该模型。没有指定时，balanced 按当前模型和策略顺序。economy 仅在可比较时按价格排序。speed、quality 缺少可比较指标时返回 missing_comparison。成功率、延迟和创作得分只预留受信输入，尚未接入数据源。禁止将默认顺序描述成效果排名。
- checked_fields 是已检查字段。valid 只表示未发现已知冲突。unverified 为缺少可靠上界的项目。requires_selection 为真时须先让用户更新设置。所有返回都带 preview_only。参数冲突、预算不够和缺价不得绕过审批。
- 估算只用已授权的完整样本和该版本费率。多解时 estimate.available 为假，required 指出区分字段。唯一匹配才返回规格、价格版本、四位小数单价和同规格总价。不能从计划模板或历史估算表补价，预览不能代替余额或审批。

## 直连与账务验证边界

[直连适配层](providers/direct-adapters.md)覆盖两条图片与三条视频协议。只接受实测组合，五条路线均保持 needs_review。离线回放覆盖 15 个提交响应和 45 个状态响应，PixVerse 仅有协议替身和此前产物证据。缺少真实交付、取消与成本对账证据时不可开放。

[积分账本](CREDIT_LEDGER.md)提供发放、冻结、逐项核销与解冻、原路退款、余额与流水、到期分批核对。隔离用例模拟两个 4 秒视频同单冻结 8 积分，无取消能力时保留原单，路线下架后继续核对。模拟两项上游均成功，第一项发布、第二项最终未交付。故意回滚后重做并再次回放，最终仅核销 4 积分、解冻 4 积分，冻结归零。该用例使用合成价格和模拟供应商，交付由测试指定。另见[归档](providers/direct-archive.md)、[队列接管](providers/direct-dispatch.md)、[交付与方案写回](providers/direct-publication.md)和[账单核查](providers/direct-bills.md)的独立证据。

## 容量、验证与回滚

- GET 使用原 read 准入和普通请求名额。认证后按会话主键、角色唯一键和 uk_conversation_agent_role 各查一行。MCP 在原轮次和会话租约检查后增加同样两次策略和选择点查。授权事务完成后再做估算、校验与排序。按 AGENT_ALLOWED_MODEL_LIMIT 限制目录，最多 64 个，默认 16。无按模型循环查库，进程使用启动时加载的目录和售价快照，单文件最多 256 KiB。沿用登录缓存与既有日志，未增加 Redis 键种类、进程、队列或后台轮询。
- 历史基线 d7a1ba7 的只读规划测试使用隔离 MySQL、TestClient、15 个授权视频模型、无固定选择、每类每轮 20 次。串行现有设置读取与推荐 P95 分别为 5.35 和 6.60 毫秒，紧接 8 路混合突发分别有 5 和 3 个请求按读限额返回 503，提示等 1 秒。间隔 2 秒后 8 路再测两类各 20 次均成功，P95 为 55.18 和 51.50 毫秒。推荐响应 2331 字节。小样本验证入口保护与恢复，不能据此声称十万用户容量。生产仍须验收分批准入、排队与持续完成能力。
- 直连配置和规格见 [test_direct_channel](../tests/test_direct_channel.py)、[test_direct_offers](../tests/test_direct_offers.py)、[test_media_capabilities](../tests/test_media_capabilities.py)。在隔离库使用 [check_direct_director](../tests/check_direct_director.py) 验证确认、入队、回放及交付，用 [check_direct_materials](../tests/check_direct_materials.py) 核对平台附件。
- 发布前按[部署清单](../docs/checklists/deployment.md)检查任务与租约、未决原单及冻结，备份配置和代码、检查 Nginx。统一更新 API、导演与全部媒体 Worker，核实配置、空目录和未授权拒绝。回滚时先停新发，保留原直连绑定、核查和解冻能力，不恢复旧生成入口。

### 旧项目与旧账号退出

[本地预处理](providers/direct-materials.md)和[原件读取](providers/direct-inputs.md)使用平台资产、工作区清单和同会话授权。图片、原片和音频没有旧项目上传、远端素材查重、外部 URL 补件或旧账号登录要求。仓内 Python 计划编译工具只处理本地输入。生成和恢复不依赖 UpDream CLI、旧账号、旧项目、旧任务号或旧报价。

素材库数据必须保留。切换不包含旧作品、旧任务和旧素材协议的迁移或兼容，也不允许删除数据、伪造授权或补发。停写时如发现未完成的原请求或资金事项，先独立核实。直连原单和[已交付的直连版本](providers/direct-local-takes.md)仍按其准确身份恢复。

## 直连执行边界

只读选模工具保持原权限。新增[服务端原计划快照](providers/direct-snapshot.md)和[媒体调度](providers/direct-dispatch.md)。私有绑定不授予新发权限，未定价的路线不能通过调用参数启用。引用素材尚未接通的模式拒绝进入直连队列，禁止丢弃引用继续。

[单参考图](providers/direct-reference.md)目前覆盖 Ark 和 OpenAI 图片编辑的精确样本。选模必须同时核验输入数量、格式、大小、输出规格和路线授权。视频和音频可从平台读取，仍须逐路线验证实际提交协议才能作为生成输入。

## 可售目录与导演确认

[售价清单](providers/direct-offers.md)与当前角色授权求交集，供应商随模型显示。每个模型和供应商组合最多一个可售版本。切换后先按当前设置重新编译，再按[方案规范](providers/direct-story.md)取原料，重新确认。对已消费原单返回原回执。[恢复矩阵](providers/direct-director.md)涵盖只读预览、确认和入队。

## 直连生成的方案写回

单张 PNG 的绑定方法及限制见[方案编译](providers/direct-story.md)。启用前验证原件归属、容量预留和[方案写回](providers/direct-publication.md)。生成图片可供审看，JPEG 不自动成为新的 PNG 编辑输入。

## 本轮直连发布范围

GPT 沿用 v2-prices-20261222。Ark 两条路线使用 v3-media-20261223，HappyWan 更新到 v4-gesture-20261223。直连订单验收以当前可售授权确定唯一版本，再按路线和版本取得目录、报价和执行凭据。禁止用保留版本发新单。以[核过的 ai-tool 报价](providers/ai-tool-prices.md)和精确探测样本为界。开放前核对原绑定、原实测记录、报价版本、配置摘要及四条 [直连订单用例](../tests/run_real_direct_orders.py)。一项不符就停止该路线新售。具体部署时间、验收结论和未覆盖项以本轮报告为准。

| 模型 | 供应商 | 样本 | 直连订单用例 |
| --- | --- | --- | --- |
| seedream-5.0-pro | ark | A1-T1、A1-E1、A1-J1 | RM-DIRECT-ARK-IMAGE-001 |
| gpt-image-2 | openai-gateway | G1.1、G1.2、G1.3、G1.5 | RM-DIRECT-OPENAI-IMAGE-001 |
| sed2 | ark | A2-T1、A2-I、A2-IA、A2-J1、A2-T5、A2-T5A、A2-T8、A2-C5 | RM-DIRECT-ARK-VIDEO-001 |
| happywan | dashscope | H1-T1、H1-D1、H1-D2、H1-D3、H1-D4、H1-T22、H1-T45、H1-G1 | RM-DIRECT-HAPPYWAN-001 |

环境中统一设置图片默认 seedream-5.0-pro、视频默认 sed2。各角色注册上表两个模型，打开会话覆盖。已保存的全局策略仍独立复核。用户可切换模型和可用供应商，当前每个模型只有一个已核准的供应商。同一模型多供应商的切换及老订单恢复用 [RM-DIRECT-PROVIDER-001](../tests/check_direct_provider_selection.py) 的受控第二部署验证。

报价有效 900 秒，冻结最久 7200 秒。仅在同一报价、原审批及可用余额核对通过后冻结。各项独立交付结算。验收账号单独按上限发放，运营账户不自动发放。停发时撤销新单授权，保留原凭证绑定、任务、已冻结订单及来源证据。前端和同类型服务的配置按[部署清单](../docs/checklists/deployment.md)统一切换。

## 已确认原片的逐镜解析

同步发布导演指令、MCP 工具说明及共享校验。核验已指定上传原片用 video_analysis_a2a create，关注点填 creative_goal。归档追问用 query 和 question，精查指定时间窗用 refine 和 focus。后续操作使用原解析回执中的 task_id、expected_revision。复验 RM-V6-LIVE-ANALYSIS-001、RM-V6-LIVE-ANALYSIS_QUERY-001 与 RM-V6-LIVE-ANALYSIS_REFINE-001 的原版本、真实读写、工具次序和服务日志。另用 RM-V6-LIVE-REFERENCE-001 验证外部候选。详情站点拒绝时应保留真实状态，不代选、不重复读取或伪造已分析结论。
