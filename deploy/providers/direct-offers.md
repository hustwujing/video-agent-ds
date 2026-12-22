# 直连路线的正式售价和新单准入

复用[路线目录](direct-runtime.md)、[实测参数](media-capabilities.md)、[审批与冻结](direct-admission.md)、[原单快照](direct-snapshot.md)和[执行围栏](direct-worker.md)。本次仅增加服务端价格和授权配置的装载、查询与校验，无新增供应商、接口、任务类别或计费规则，[候选价格导入](ai-tool-prices.md)不授予售卖权限。遵循[媒体规范](../../docs/standards/13-media-providers.md)、[积分规范](../../docs/standards/14-credit-settlement.md)、[任务恢复](../../docs/checklists/task-extension.md)及[积分故障矩阵](../../docs/checklists/credit-fault-recovery.md)。

## 设计与恢复矩阵

| 阶段与故障 | 决策、证据及后续动作 |
| --- | --- |
| 启动缺少售价文件、该路线未报价、已停用或未核准 | 有目录的模型保留直连归属。新单明确提示不可用，保留原方案，禁止换路、CLI 回退或按零价收费。原路线仍登记查询及核查能力。 |
| 存在非法配置、重复身份、实测范围或账号漂移 | 启动校验拒绝整份有误配置，不输出原文。停发期间恢复匹配版本，必要时撤下售价文件，以完整原目录和凭证恢复原单。禁止遗失原有绑定。 |
| 有效报价、成员混用、缺项或参数变更 | 服务端按媒体域、模型、准确版本和实测组合取价。缺少已批准组合拒绝报价。组合、售价、期限或路线变化必须重新确认，不复用旧授权。报价无上传、付费、冻结副作用。 |
| 重复确认、跨实例、连接中断或审批到期 | 沿用会话锁内的 owner、turn、方案版本、原报价和审批检查，按同一审批入队及整批冻结。未提交整体回滚，提交未知按原键查回，禁止新建第二单。 |
| 排队后下架、取消、失租、退出或接管 | 新发前仍查原授权、原租约、冻结及截止。未发明细按原任务结清。已有意图不能重新派发，原单按批准快照恢复，不取当前价格或切换版本。 |
| 在途超时、供应商拒绝、迟到回执或终态冲突 | 复用原请求及证据。受理未知只查原请求，缺能力保留待核，明确拒绝或未交付按原明细解冻。不可取消则说明并继续收集，旧租约只补原事实。 |
| 生成成功、下载或归档失败、回滚 | 仅恢复原结果。有效交付与核销同事务提交，过期无交付解冻，迟到不补扣。独立记录供应商成本。回滚保留全部未决身份、冻结期限、交易及凭据。 |

## 私有文件与版本

[加载器](../../shared/direct_offers.py)在进程启动时读取一次 `.data/config/direct-offers.json`，复用 [direct_runtime](../../shared/direct_runtime.py) 的私有文件校验。目录 0700、文件 0600 或 0400，由服务账号持有。禁止符号链接、多硬链接和共享写权限。根对象限 `version` 整数 1、`routes` 数组 1 至 32 行，文件最多 256 KiB。严格 UTF-8，每个对象禁止重复键和额外字段。没有售卖授权时可以不安装此文件。已安装售价却缺目录、悬空授权、版本不匹配、重复记录或其他非法内容一律拒绝启动。排障只输出阶段、行号与异常类型，严禁打印私有对象、文件内容、凭证或用户输入。

目录和售价文件由同一受控发布流程管理，服务端报价和统一媒体执行进程使用相同内容。仅媒体执行进程加载 direct-runtime.json，售价文件永远不接收真实根地址、凭据、用户数据或任务 ID。每个 `routes` 元素须且仅须以下字段。

| 字段 | 必须满足 |
| --- | --- |
| route_id、version、price_version | 精确匹配目录中的唯一版本。price_version 使用下述条款摘要，拒绝 unpriced、旧摘要或同版改价。 |
| prices | 非空对象。键为[能力文件](../../shared/media_capabilities.py)中本路线准确的 case，值为只含 unit_weight、reference_weight、minimum 的对象。只开放其中逐项核准的组合，不能做规格的交叉组合或推测其他档位。 |
| ttl_seconds、valid_seconds | 分别为冻结持有期限与审批报价有效期，单位秒。采用现有账本和审批协议的正整数范围 1 至 2147483647，拒绝布尔值、字符串、浮点数。没有默认值。此范围只约束存储和协议，实际期限须按实测等候、执行、回收和归档耗时审批。均按数据库时钟计，批准或重放不得延长原截止。 |
| evidence_id | 独立售卖验收记录的非敏感编号，遵守 RouteAccess 标识格式。从记录可追溯到协议和部署验证、账号归属、逐组合价格审批、实际期限依据、计费和取消边界、交付和异常演练。不能仅填模型探测编号代替验收。 |
| verified、deployed、allowed | 三个严格 JSON 布尔值，对应完成验证、已核实部署、管理员允许售卖。三者全真且目录中 active 为真才产生新发授权。任意一个为假即停发，原版本保留。 |
| binding | 通过 binding_digest(access) 计算，绑定完整 MediaRoute、证据及三个开关，防止跨账号、区域、端点、部署、能力或定价错配。审批记录、权限核验和部署一致性由发布方承担。摘要只能检测内容漂移，不能代替授权。 |

按[正式计价](../../shared/credit_pricing.py)以积分整数或十进制字符串表示费率。每张图片含一份 unit_weight 和实际参考图数乘 reference_weight，视频按已授权时长秒数乘 unit_weight，视频 reference_weight 必须为零。费率精度最多六位，逐项汇总后四舍五入至四位再应用可精确入账的最低价。单项必须正价且能写入账本。订单合计以已取整明细相加，受[整批上限](direct-batch.md)约束。1 积分为 10000 个记账单位。无免费冻结、代理估算兜底或供应商外币自动换算。计量、供应商账单及用户积分分别核对。

## 生成与发布

以下命令只向终端输出两份**合成测试**示例。示例使用虚构账户、端点摘要、计价和期限，关闭所有准入开关。不得直接安装或把数字当成生产推荐值。

```sh
PYTHONPATH=.:tests:experiments/video-agent .venv/bin/python -B - <<'PY'
import json
from test_direct_offers import offer_pair
catalog, offer = offer_pair('ark-image', cases=['A1-T1'], active=False,
                            verified=False, deployed=False, allowed=False)
for row in (catalog, offer):
    print(json.dumps({'version': 1, 'routes': [row]}, indent=2))
PY
```

发布流程按[部署清单](../../docs/checklists/deployment.md)执行。新增路线版本时，先在受控环境按核准资料生成 `price_version(route_id, prices=prices, ttl_seconds=ttl_seconds, valid_seconds=valid_seconds)`。摘要覆盖该路线 ID、期限及选中 case 的实测行和精确费率。使用相同金额的其他字符串表示也视为不同输入。把结果写入新目录行和新售价行，再以新目录生成 MediaRoute，按 `binding_digest(RouteAccess(route, evidence_id, verified, deployed, allowed))` 填入售价行的 binding。修改许可开关或证据时重新计算 binding。Worker 的凭证绑定仍按[原运行资源说明](direct-runtime.md)单独生成。两个 binding 所属文件和作用不同。

1. 核查现有订单、在途尝试、待审批范围、异常恢复和回退版本。备份代码与所有私有文件。禁止在原版本上更换价格、期限、售卖组合、模型、部署或供应商账号。保留全部原版本，新增版本须重新验收。仅停发可从售价文件删除对应行，最后一条删除时撤下整个售价文件。
2. 停发后将核对过的一组文件以私有临时文件原子替换，受影响的 API、导演与媒体 Worker 统一更新和重启。禁止在 SQL 事务中重读文件、按实例覆盖或部分更新后混跑。目录和服务授权版本不一致时维持停发。新单前验证实际服务启动结果、各模型的开放范围、禁用场景、历史查询和到期解冻，再按已批准预算执行端到端验收。
3. API 与导演启动时调用 `direct_channel.configure(load_catalog())`，内部执行 `load_offers`。媒体端先取得 `runtime = load_runtime()`，有原单时必须保留其完整目录、身份和资源。执行 `offers = direct_channel.configure(runtime or load_catalog())`。无执行配置但 offers.access 非空时拒绝启动。有执行资源时应用 `runtime.with_access(offers.access)` 的返回值，原 registry 默认无新发权限。缺少正式售价时返回空授权，保留已有版本的 reconciler 和 recover。配置损坏应在停发期间更正或撤下售价文件并重启，不能用错误配置跳过原账本。
4. `offers.installed` 表示存在已安装目录。`offers.has_model(role, model)` 包含未启用和历史版本。`offers.resolve(role, model)` 仅返回已授权 Offer。缺少可用模型或未售卖的实测组合抛出 generation_route_unavailable。消费者只使用 `offer.samples` 已授权的行和 `offer.policy_for(intent, reference_images=count)` 生成原始 Plan，意图中不含图片字节，引用计数来自宿主授权绑定。Plan 使用 `offer.route` 和 `offer.ttl_seconds`，审批使用 `offers.registry` 及 `offer.valid_seconds`。配置及原始样本对象不能直接返回给用户。仍须核验会话设置、owner、额度、版本和本次选择。

## 验证边界

[隔离测试](../../tests/test_direct_offers.py)使用合成私有文件，覆盖目录不存在、空授权、任一开关关闭、失效授权、越权读取、篡改价格及期限、摘要错配、非法数字、重复键、账户漂移、原视频下架后核查及五条已知路线共 11 行参数。造价与存储均不使用线上账户。执行以下命令时无需数据库、供应商调用或真实凭据。

```sh
PYTHONPATH=.:tests:edit-worker:experiments/video-agent .venv/bin/python -B -m unittest test_direct_offers test_direct_runtime test_direct_media_adapters test_direct_story test_direct_snapshot check_credit_pricing check_media_routes
.venv/bin/python -B tests/check_coding_standards.py
```

单进程启动后按角色、模型和公开供应商查已批准的不可变映射，每次最多核对本路线的实测行数，当前最多 5 行。无新增 SQL、连接、Redis 键、远端 I/O、线程、队列或额度。单进程同一 A1-T1 合成意图每轮 10000 次、5 轮中位数，仅校验完整规格 121.7 ms，增加按模型解析和定价选择后 134.3 ms，增量约 1.26 微秒每项。未测试十万用户混合到达，未核实生产定价、凭证、真实付费、跨服务发布或真实吞吐。启用前仍须完成[逐路线验收](../../docs/checklists/provider-integration.md)和[积分接入](../../docs/checklists/credit-integration.md)。

## 选模、查询与切换的恢复矩阵

| 操作 | 约束与失败恢复 |
| --- | --- |
| API 或导演查询 | 先核对登录会话或运行租约，按原 SQL 读取策略与会话设置，再使用本进程的启动快照。只列出登记、策略、正式授权三者交集。未装目录或仅有未定价的探测目录时返回空集。当前选择失效仍可读取目录并显式切换，不自动改为其他模型。 |
| 规格、估算与推荐 | 仅使用同一模型的已授权完整规格。部分字段多解时列出有区别的字段，禁止推测默认价。缺价或超预算不进入限定预算的推荐。无素材读取、任务入队、冻结或外部调用，不夺取用户选择权。 |
| 切换或跨实例重复保存 | 读取已保存选择与当前可售范围。保存按原 owner、角色、revision 和 request_id 核验，首次写入需重验实际生效模型的售卖授权，含切回默认模型。已有回执按原内容读回。冲突或失效不写入，既有订单不切换或重计价。 |
| 发布、部分配置不可用或回滚 | 查询和选择使用同一版本的配置，不能从未授权路线或旧估算器补价。停发时先核对原在途任务，原身份查询与积分结算保持运行。恢复一致版本后再放行。 |

[五项查询](../MEDIA_SELECTION.md)同时返回当前 provider 和按模型索引的 providers。单模型查询以此次明确指定的模型为准。能力限制、样本、跨字段校验与推荐使用已定价组合，过滤内部证据编号。唯一匹配时估算回显 specification、版本、单价和同规格总价，未确定报价的规格不得通过预算筛选。仍以正式审批、授权素材与真实计划为最终依据。会话设置的 policy.allowed_models 仅列出当前可售模型，旧选择保留并标记不可用。policy.providers 仅列出默认供应商，policy.provider_options 按模型列出全部可售供应商。见[同模型选择](direct-provider-selection.md)。管理员编辑全局策略仍取完整的 policy.managed_models。后端保存前验证精确投放模型和供应商，不能凭页面列表授信。前端须按[部署清单](../../docs/checklists/deployment.md)通过不可变静态目录发布。

授权查询沿用同一策略与会话点查，模型列表由 AGENT_ALLOWED_MODEL_LIMIT 约束。各模型的筛选、估算无 SQL 和文件读取，推荐最多返回五个候选和五个排除原因。设置写入沿用原锁序、CAS 和幂等回执。没有新增 SQL 或 Redis 操作。直连和旧规划合计 93 项本地测试通过，另以隔离 MySQL、API TestClient 与导演 MCP 比对五项返回，检查停发拒绝、原保存回执复用且任务和供应商记录不增加。旧规划隔离测试 2 项通过。Chromium 使用受控 HTTP 回执验证不可用选择、供应商标签、可用模型切换和管理员全量编辑。首次脚本的 Playwright 选项禁用断言失败，改用浏览器原生 option.disabled 复测通过。以上均未发起真实生成。
