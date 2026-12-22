# ai-tool 用户积分候选价

2026-12-22 核对 [ai-tool 公开计价策略](https://www.updream.cn/api/credit/billing/policies) 的 281 行快照，SHA-256 为 `2c5d33c5e9fd28a846ea81ef066527114a39a5553cf529b0ad141bee61534764`。计价方式参照 ai-tool 提交 a4a004cba6 的 credit_service.py 和 video_generation.py。取公开标价，不含用户折扣。公开行未提供最低消费时按零附加下限导入。此处不推断供应商实扣，独立[核对供应商单据](direct-bills.md)。

| 路线和样本 | 输入与输出 | 每项积分 |
|---|---|---:|
| GPT Image 2 G1.1、G1.3 | 1k/low，1024×1024 或 1344×576 | 10 |
| GPT Image 2 G1.2 | 1k/low 编辑，一张参考图加 20 | 30 |
| GPT Image 2 G1.5 | 4k/low，3840×2160 | 35 |
| Seedream 5.0 Pro A1-T1、A1-E1、[A1-J1](direct-chain.md) | 2048×2048，文生图或单图编辑 | 60 |
| Seedance 2.0 A2-T1、A2-I、A2-IA、[A2-J1](direct-design-video.md) | 480p，4 秒，每秒 50 | 200 |
| Seedance 2.0 [A2-T5、A2-C5](direct-continuation.md)、A2-T5A | 480p，5 秒静音文生或续拍、5 秒有声文生 | 250 |
| Seedance 2.0 A2-T8 | 480p，8 秒静音文生 | 400 |
| HappyWan [H1-T22、H1-T45](long-outputs.md) | 480p，22 秒有声文生或 45 秒静音文生，每秒 30 | 660 或 1350 |
| HappyWan H1-T1 | 480p，2 秒，每秒 30 | 60 |
| HappyWan H1-D1、H1-D2、[H1-D3](dual-reference.md) | 480p，2 秒输出加 2 秒原片，各每秒 30 | 120 |
| HappyWan [H1-D4](dual-reference.md) | 480p，5 秒输出加 5 秒原片，各每秒 30 | 300 |
| HappyWan [H1-G1](template-reference.md) | 720p，指定模板 5 秒静音输出加 5 秒含音轨原片，各每秒 60 | 600 |
| PixVerse v7 PVT1 | 480p，3 秒，每秒 30，仅离线候选 | 90 |

sed2 映射 doubao-seedance-2-0，图加音频仍无参考视频。该档无独立有声行时沿用同档通用价。happywan 的参考视频使用普通行并加原片秒价，仅允许已校验原片与输出等长的固定组合。双视觉参考使用静音行，不另计图片费。审计文件保留两项权重，报价使用两项之和乘以输出秒数。公开价表存在 paiwo-v7 行，ai-tool 此版本的执行代码仅实现 PixVerse V6 Max。V7 仅有本项目探测，未授权售卖。G1.4 的 1024×640 和 A1-T2 的 960×960 缺对应档位，不就近套价。

## 导入和验证

在受控目录保存公开价表原文，经独立核对后提供摘要。以下候选期限为审批有效 900 秒、冻结期限 7200 秒，正式启用前须复核。省略 output 只验证。文件不得进仓库。

```sh
umask 077
PYTHONPATH=. .venv/bin/python -B -m scripts.import_ai_tool_prices \
  --source "$PRIVATE_FILE" --sha256 "$APPROVED_HASH" \
  --ttl-seconds 7200 --valid-seconds 900 --output "$NEW_AUDIT"
```

1. [导入程序](../../scripts/import_ai_tool_prices.py)仅离线读取最多 1 MiB、2048 行。摘要不符、所需价格缺失、重复或非法均中止。核对 audit 和 routes，按[报价测试](../../tests/test_ai_tool_prices.py)逐项复算。生产运行时不访问 ai-tool，不新增后台任务、SQL、Redis 或网络调用。
2. 以复算结果调用 stage，输入只包含每条路线一个关闭的 unpriced 探测版本。返回新增目录行和价格行。按[私有运行配置](direct-runtime.md)保留原版本，将新增行与原计费账号、端点、下载域名及凭据重新绑定。四个 v2-prices-20261222 版本共 12 项，PixVerse 未安装。active、verified、deployed、allowed 全为假，价格来源摘要只证明取价，不能替代[售卖授权](direct-offers.md)。
3. [部署](../../docs/checklists/deployment.md)前排空任务并备份原配置、代码和标记。停止读写服务后成组安装目录、运行绑定和价格文件。核对 load_catalog、load_runtime、load_offers 的覆盖、版本及可售集为空。验证原表、Nginx、同类实例配置和健康状态。无 DDL。回滚时停服恢复全套原文件和代码，原先没有价格文件则移走新增文件。任何已使用版本必须保留至原单全部处理完毕。
4. 改价重建版本。审批超时或授权不符拒绝新单，重试、恢复和迟到回执按原单处理。禁止依据供应商用量、第三方估价或新价修改原冻结、核销或解冻金额。隔离测试不代表十万用户并发验收。
