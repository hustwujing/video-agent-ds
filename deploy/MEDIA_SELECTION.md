# 多供应商生成与选模实施方案

本次按模型中心、积分中心、生成中心、Agent 工具层拆分共享模块。复用现有进程和入口预算。用户可分别决定图片、视频模型，目标支持自动推荐、指定模型、指定模型及路线。明确选择失效时停止，不跨供应商回退。全片优先保持一致，单镜改动须重新核价确认。创作效果评测暂缓，仅预留可空评分，不采集样本、不虚构质量顺序。

## 开发顺序与边界

1. 接入五个只读工具和同源 API，依据实际授权模型及已知参数做推荐与费用预览。使用现网配置期间仅展示当前已开放的模型，不新增付费授权。已有审批继续复核完整方案、镜头和素材。
2. 并行在隔离库实现积分服务及独立预置入口，在受控测试中实现五条[直连协议](providers/README.md)。直连候选与现网目录隔离。按[积分故障矩阵](../docs/checklists/credit-fault-recovery.md)和[逐路线门槛](../docs/checklists/provider-integration.md)补齐兼容迁移、并发对账、素材归属、真实用户交付、成本和取消验证。
3. 以服务端保存的报价和审批启动冻结及任务。执行前二次核对范围，独立恢复原请求及资金。不可取消须告知并继续履约，按成功交付结算，最终未交付由平台承担。用户确认前再改变路线需刷新方案，确认后禁止改写原单。
4. 接入用户切换、模型参数面板和流水明细。先打通一图一视频，再验证同模型多渠道、逐镜切换及混合故障，完成容量和停机恢复检查。清点所有原单，验收无 UpDream CLI 与凭证的环境后移除旧提交及恢复依赖。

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

2026-12-22，基线 d7a1ba7。接入第 1 步，交付第 2 步的独立实现和隔离验证。当前目录仍取现有模型授权。只读查询不访问外部服务，不写任务和账本。已有生成、确认、取消和恢复走原路径。本次不改前端，不开放新路线，不启用积分消费。

| MCP 名称 | 共享实现 | 调用结果 |
| --- | --- | --- |
| media_list_models | [授权目录](../shared/media_catalog.py) | 返回当前角色可选模型、默认值、当前选择与修订号 |
| media_get_capabilities | [能力表](../shared/media_capabilities.py) | 返回模式、字段、组合限制及未探明的边界 |
| media_validate | [规格校验](../shared/media_validation.py) | 只检查给出的字段，列出问题、范围及未验证项 |
| media_estimate_cost | [费用预览](../shared/media_quote.py) | 先校验再按已发布的模型与分辨率估算，同规格逐项累计 |
| media_recommend_models | [推荐排序](../shared/media_recommendation.py) | 先按授权、参数、可用性与总预算筛选，最多返回 5 个候选和 5 个排除原因，另报总数 |

两个入口调用同一份[查询逻辑](../shared/media_planning.py)。[导演工具](../dsh-worker/media_tools.py)只接收参数，身份来自当前输入、租约与轮次。[HTTP 接口](../api/media_models.py)沿用会话登录。路径为 GET /api/conversations/{cid}/media-models/{operation}，operation 取工具名去掉 media_ 的部分。下例只读，调用者已登录且可访问该会话。

```http
GET /api/conversations/{cid}/media-models/recommend_models?role=video&duration_sec=5&resolution=720p&count=1&budget=300&preference=economy
```

对应 MCP 工具 media_recommend_models 的参数如下。

```json
{"role":"video","requirements":{"duration_sec":5,"resolution":"720p"},"count":1,"budget":"300","preference":"economy"}
```

- role 为 image 或 video。model 只用于已授权模型。查询清单不传 model。估算和校验至少提供一项[支持的规格](providers/media-capabilities.md)。只传提示词长度、参考数量等结构化字段，不传正文、地址和凭证。HTTP 查询最多 2048 字节、15 个键，不可重复。count 默认 1，受 GENERATION_SCOPE_TARGET_LIMIT 限制。预算用非负积分字符串，最多四位小数。
- 用户显式指定或会话固定了模型时，推荐只核对该模型。没有指定时，balanced 按当前模型和策略顺序。economy 仅在可比较时按价格排序。speed、quality 缺少可比较指标时返回 missing_comparison。成功率、延迟和创作得分只预留受信输入，尚未接入数据源。禁止将默认顺序描述成效果排名。
- checked_fields 是已检查字段。valid 只表示未发现已知冲突。unverified 为缺少可靠上界的项目。requires_selection 为真时须先让用户更新设置。所有返回都带 preview_only。参数冲突、预算不够和缺价不得绕过审批。
- 图片未指定分辨率时回显采用的默认值。视频缺时长或分辨率时 estimate.available 为假，required 指出缺项。估算使用现有发布文件中的 credit_estimates，积分以四位小数字符串返回，不表示余额或承诺价格。正式确认仍需真实素材、最终计划、准确集合及原审批流程。模型切换需重算，禁止直接消费估算数据。

## 直连与账务验证边界

[直连适配层](providers/direct-adapters.md)覆盖两条图片与三条视频协议。只接受实测组合，五条路线均保持 needs_review。离线回放覆盖 15 个提交响应和 45 个状态响应，PixVerse 仅有协议替身和此前产物证据。缺少真实交付、取消与成本对账证据时不可开放。

[积分账本](CREDIT_LEDGER.md)提供发放、冻结、逐项核销与解冻、原路退款、余额与流水、到期分批核对。隔离用例模拟两个 4 秒视频同单冻结 8 积分，无取消能力时保留原单，路线下架后继续核对。模拟两项上游均成功，第一项发布、第二项最终未交付。故意回滚后重做并再次回放，最终仅核销 4 积分、解冻 4 积分，冻结归零。该用例使用合成价格和模拟供应商，交付由测试指定。实际文件归档、生产队列接入与持续对账仍待完成。

## 容量、验证与回滚

- GET 使用原 read 准入和普通请求名额。认证后按会话主键、角色唯一键和 uk_conversation_agent_role 各查一行。MCP 在原轮次和会话租约检查后增加同样两次策略和选择点查。授权事务完成后再做估算、校验与排序。按 AGENT_ALLOWED_MODEL_LIMIT 限制目录，最多 64 个，默认 16。无按模型循环查库，估算配置在发布进程中读取并缓存，最多 1 MiB。沿用登录缓存与既有日志，未增加 Redis 键种类、进程、队列或后台轮询。
- 隔离 MySQL、TestClient、15 个授权视频模型、无固定选择、每类每轮 20 次。串行现有设置读取与推荐 P95 分别为 5.35 和 6.60 毫秒，紧接 8 路混合突发分别有 5 和 3 个请求按读限额返回 503，提示等 1 秒。间隔 2 秒后 8 路再测两类各 20 次均成功，P95 为 55.18 和 51.50 毫秒。推荐响应 2331 字节。小样本验证入口保护与恢复，不能据此声称十万用户容量。生产仍须验收分批准入、排队与持续完成能力。
- [单测](../tests/test_media_planning.py)逐模型对照原编译器的费用配置。[隔离联测](../tests/check_media_planning.py)验证 API、MCP 调用和日志、权限、失租、取消及索引。需私有测试环境提供本机 MySQL 隔离库权限。不得在业务库运行候选积分 DDL。
- 发布前按[部署清单](../docs/checklists/deployment.md)检查任务与租约、备份配置和旧包、检查 Nginx。无生产数据库迁移和新增配置。同步 API、导演和共享模块，重启 API 及全部导演实例，核验同类实例配置、受保护入口、工具清单与健康。旧媒体 Worker 路径不变。回滚前排空相关任务，按前版包恢复文件及部署标记，重启同组服务，保留历史任务、诊断和旧凭证。

```sh
PYTHONPATH=.:tests:experiments/video-agent .venv/bin/python -B -m unittest test_media_planning test_media_capabilities test_direct_media_adapters
PYTHONPATH=.:tests:experiments/video-agent .venv/bin/python -B -m unittest check_media_planning
.venv/bin/python -B tests/check_credit_ledger.py
```
