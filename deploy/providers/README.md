# 图片、视频直连与积分结算发布记录

2026-12-22。基线 `cf4bc78`。五条路线仅用于受控探测，均为 **needs_review**。本次发布包含纯函数、离线测试和验收资料。生产 API、导演、统一媒体 Worker、网关、前端都还没有调用新模块。线上生成仍使用原协议，未新增可选项，不写用户账本。不得据此移除旧任务的恢复凭证。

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

本批未增加线上 SQL、Redis、网络调用、队列、配置和服务进程。注册表构建受服务端条目上限约束，解析与单项结算均无扫描。部署只同步受控文件并验证字节、离线测试、原配置和服务健康。回滚时恢复本次发布前的文件和部署标记，不触碰私有回执、余额及既有任务。
