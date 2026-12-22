# 图片、视频直连与积分结算发布记录

本次停机安装[积分与执行六表](credit-migration.md)，运行[发放工具](credit-grants.md)需要明确的批准清单。[批次](direct-batch.md)与[审批入队](direct-admission.md)已接入共享事务。未开启直连下单、自动发放或真实扣费。切换时停机替换执行器，不以 CLI 作直连故障回退。

历史基线 `cf4bc78`。五条路线仅用于受控探测，均为 **needs_review**。[选模方案](../MEDIA_SELECTION.md)已将现网模型的只读查询接入 API 与导演。[直连适配器](direct-adapters.md)、[候选能力](media-capabilities.md)和[积分账本](../CREDIT_LEDGER.md)保持独立，未接入生产生成。线上生成仍使用原协议，未新增可选项，不写用户账本。不得据此移除旧任务的恢复凭证。

本轮已在隔离库连通[单项 Worker](direct-worker.md)、[原请求及待核账投影](direct-execution.md)、[供应商和模型对账能力](reconciliation.md)及[明细承担方](../CREDIT_LEDGER.md#查一笔订单谁承担)。三条视频协议支持原任务号查询。无回执时按追踪号反查和按单查实际账单均未通过真实网关验收，不得开启。下方历史发布说明仅适用于对应批次。

## 从参考实现到目标路线

| 旧配置 | 参考项目与实际路径 | 关键区别及验证记录 |
| --- | --- | --- |
| gpt-image-2 | ai-tool，OpenAI 兼容代理，同步生成或编辑 | [G1](openai-image.md) 明确质量、像素及参考图顺序，核对版本生命周期 |
| seedream-5.0-pro | Ali 的 seedream-5.0，内部网关转方舟 | [A1](ark.md) 不能按别名推断 Flash。ai-tool 还分开配置普通与 Pro 接入点 |
| sed2 | Ali 视频网关，Seedance 私有部署 | [A2](ark.md) 按部署和账号绑定，不能换为公开模型 ID 续查 |
| happywan | Ali 单独工作空间，异步提交与查询 | [H1](happywan.md) 标准版与 prime 分开。ai-tool 旧 Wan 调用不代表兼容 |
| paiwo-v7 | Ali 的 pixverse-v7，国内 OpenAPI v2 | [PVT1](pixverse-v7.md) 仅候选映射，供应商积分另计 |

### 复核入口

- Ali @ `aea2785` 的 src/sandbox_harness/common/catalog/media_catalog.py 与 services/media_worker/media_worker.py 分别描述目录及调用。核对运行配置的媒体目录、图片视频上游、私有模型覆盖、百炼工作空间和 PixVerse 基址。参考服务图片、视频四项均声明不支持取消。参考目录内的语音与 3D 不在本次范围。
- ai-tool @ `3f1e00de2e` 的 common/config.py 提供 OpenAIImageConfig、ArkConfig、WanVideoConfig 等。参考 common/image/providers/openai_image.py 的生成与编辑分流，common/video/providers/ark.py 的内容组装、创建、轮询与提取，common/video/providers/wan.py 的异步任务身份。仅服务端注入凭据，不迁移参考源码中的默认密钥、原报文日志、静默降级或自动重提逻辑。
- [旧目录](../../shared/generation_profiles.py)有 18 个图片及 15 个视频配置。ai-tool 公开目录含 12 个图片和 22 个视频键。六个与旧目录同名，除首批中的 gpt-image-2、seedream-5.0-pro、sed2 外，还有 kling-v3-omni、sed2-fast、sed2-mini。其余 25 个既不在首批，也没有 ai-tool 同名键。首批以外共 28 个都须另行核实，禁止按相似名称自动迁移。
- 用 [离线检查](../../tests/check_reference_media_catalog.py) 比对这三个版本的公开源码字面量。参数路径指向本机独立参考仓库，脚本不执行参考项目或加载私有配置。结果包含逐域差集与 GPT 的 24 个尺寸组合。

```bash
python3 -I tests/check_reference_media_catalog.py --ai-tool "$AI_TOOL_ROOT" --ali "$ALI_ROOT"
python3 tests/check_coding_standards.py
PYTHONPATH=. python3 -m unittest discover -s tests -p 'check_credit_*.py'
PYTHONPATH=. python3 tests/check_media_routes.py
```

## 真机结果复核

2026-12-22 共 16 次创建请求。11 个有效媒体文件包括 8 张图片与 3 个视频。另有 3 次同步参数拒绝、1 次异步任务失败、1 次限流。无受理不明的遗留原单。供应商账户未做独立账单核销，禁止从 HTTP 状态推算实际金额。

[版本化实测样本及复核脚本](../../tests/check_media_probe_evidence.py)记录逐例规格与摘要。在持有原始证据的受控主机上运行 `python3 -I tests/check_media_probe_evidence.py --evidence-root "$PROBE_ROOT"`。脚本不调用业务 API。原始文件、回执和敏感信息不进 Git。公开契约、实测子集和生产开放集分别管理。实测文件的精确帧数只用于本批回归，不构成所有视频的通用容差。

## 接线前必须保持的边界

1. [路线注册](../../shared/media_routes.py)为服务端不可变快照，适配器按媒体域、协议与版本复用。新请求需通过实测验收、部署登记和管理员允许三项检查。按本次选择、会话、默认的顺序解析，失效选择禁止静默回退。确认前后复核完整绑定、范围和报价，切换后须重新确认。原请求按原账户、端点、协议版本及任务或受保护的同步结果引用恢复。禁止将恢复对象当作新提交许可。
2. [计价](../../shared/credit_pricing.py)及[单项结算](../../shared/credit_settlement.py)是无 I/O 的计算模块。金额、冻结、时间和已交付事实都须来自服务端。接线时先在隔离库验证[积分接入](../../docs/checklists/credit-integration.md)与[故障恢复](../../docs/checklists/credit-fault-recovery.md)。生产售价、期限、初始发放数量未设置。没有真实供应商账单时保持成本未知。
3. 实测统一用经授权的参考测试身份、自制静物、单请求单产物、同路线串行。逐例登记输入摘要与意图，再直接请求对应端点。禁止重试创建。分开记录 HTTP、业务码、远端受理、真实文件、计费用量和独立账单。请求与原始结果仅留在受限目录，禁止进入普通日志及仓库。这里的直调只验证供应商协议，产品工具、用户交付和积分消费仍待验收。
4. 按[模型探测](../../docs/checklists/model-probing.md)补齐所有拟开放模式与边界，按[供应商接入](../../docs/checklists/provider-integration.md)验收报价、错误透传、历史恢复、取消、无 CLI 和跨供应商切换。按[部署清单](../../docs/checklists/deployment.md)清点历史任务和未决成本，验证备份、迁移、回滚不重发。单例探测不证明十万用户到达下的分批准入与持续交付。

基线的纯函数批次未增加线上 SQL、Redis、网络调用、队列、配置和服务进程。注册表构建受服务端条目上限约束，解析与单项结算均无扫描。部署只同步受控文件并验证字节、离线测试、原配置和服务健康。回滚时恢复本次发布前的文件和部署标记，不触碰私有回执、余额及既有任务。

## 生成错误视图发布补充

按[分层错误映射](../../docs/ERROR_CONTRACTS.md#图片和视频生成的分层错误)验收。直连模块仍未进入生产生成路径。五份真实错误回执在隔离的本地进程重放，检验用户视图、受控日志参数、同范围 Agent 及重读的一致性。日志输出用替身接收，未追加供应商请求。不能据此宣称数据库、实际 Agent、SSE 与历史已完成直连验收。

现有 CLI 的提交异常、匹配失败及对账终态在原私有 JSON 回执内追加受控诊断。旧版本读者忽略新增字段。日志事件数不变，新增两个可选短码。诊断摘录上限 280 字符，同一任务继续限制为 100 个目标、300 次尝试。终态、进度与接续事件写入前剔除私有明细，任务查询与历史读取同样处理。保留原页行数和字节预算，原任务、授权、队列、入口限额、Redis 与 SQL 语句不变。没有新增外部调用、配置、依赖或前端资源。本次没有进行十万用户并发压测。

发布前核对任务、未决原单和租约，备份配置、代码与部署版本，检查 Nginx。无 DDL 或历史回填。排空后先更新 API 并确认就绪，再更新全部导演及媒体 Worker。核对同类实例配置、健康、错误日志和原任务状态。在隔离库运行 check_external_reconciliation、check_provider_outcomes、check_provider_deletion 的失租用例与 test_history_crash_replay，配合 test_generation_error_views 验证授权输入与所有公开读路径。安装版 CLI 对接本地替身，不调用付费上游。

回滚时先排空写者，回退媒体 Worker 逻辑，保留公开过滤与导演摘要。已经写入私有诊断后，禁止直接恢复会透出私有字段的旧读取逻辑。用兼容补丁发布并按实际版本更新部署标记，不清理账本、不补发任务。

## Media Worker 调度接入

按[配置说明](../SERVICE_CONFIGURATION.md#图片和视频直连配置)、[执行预算](async-execution.md)、[领取和接管](direct-dispatch.md)及[独立解冻](credit-expiry.md)验收。当前只部署保留绑定，四条路线未定价且不新发。真实 Ark 图、视频协议探测和真实私有对象读写分别验证。导演端尚未切换直连，不能以此认定产品已移除 CLI 或端到端收费通过。

[单张参考图的接入与验证](direct-reference.md)覆盖平台附件、服务端授权、取件、异步传输和原请求接管。图片编辑当前只允许已实测的规格。
