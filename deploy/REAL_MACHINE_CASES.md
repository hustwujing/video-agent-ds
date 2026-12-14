# 516 个真机 Case 集合

权威清单是 [`tests/real_machine_cases.json`](../tests/real_machine_cases.json)，由 `scripts/build_real_machine_manifest.py` 生成并强制校验：原有 61 条、新增 455 条、总计 516 条，Case ID 不重复。每条显式声明 `fidelity`；52 条 `end_to_end_no_mock` 涵盖真实供应商/沙箱、阶段工具、HTTP 用户行为、分布式导演、部署浏览器、任意附件、V4 发现/剧本及 10 条媒体生成阶段验收。付费 Case 未授权时 runner 记录 `skipped`，不能记成通过。

| 证据分类 | 数量 | 边界 |
| --- | ---: | --- |
| `browser_contract` | 16 | 实际 Chromium，受控 HTTP/事件，不等于线上完整业务 |
| `end_to_end_no_mock` | 52 | 真实部署/云依赖链路；每条另注明导演、供应商及语义验收范围 |
| `isolated_capacity` | 1 | 十万实际 HTTP 到达及抽样浏览器，受控执行器，不是供应商容量认证 |
| `real_dependency` | 171 | 隔离真实 SQL/文件/进程等，不能外推云依赖可用性 |
| `real_dependency_with_fault_injection` | 276 | 受控故障及真实 SQL/文件/编译器等，外部替身明确标注 |

Mock 不再作为统一的“真机通过”证据。纯逻辑与定向故障注入可保留 Mock，但必须分别标记为 `real_dependency_with_fault_injection` 或普通单测；跨服务可用性只由无 Mock 端到端和真实依赖 Case 支撑。

## 执行

```bash
PYTHONPATH=. .venv/bin/python scripts/build_real_machine_manifest.py --output tests/real_machine_cases.json
PYTHONPATH=. .venv/bin/python scripts/run_real_machine_cases.py \
  --manifest tests/real_machine_cases.json \
  --output .data/real-machine-results/all.json
```

修复后按影响范围回归示例：

```bash
PYTHONPATH=. .venv/bin/python scripts/run_real_machine_cases.py \
  --affected media_scheduler --affected provider \
  --output .data/real-machine-results/media-provider.json
```

测试报告位于 `.data/`，不提交真实凭证、用户正文、日志和测试对象。仓库只提交脱敏数量、Case 定义及最终汇总。

付费生成、服务重启、10 万结构基准和终极 10 万到达均是 exclusive。付费上游默认最多等待 2400 秒，可用 `XIAOBAI_REAL_PROVIDER_TIMEOUT` 调整。若超时时上游 task_id 仍已受理，Case 必须保留对话、job、精确素材引用和 provider attempt，继续查询原 task_id，不得清理后重新提交。

## 错误素材的用户验收标准

错误响应必须同时回答：发生了什么、哪个文件/字段/标识有问题、用户应该如何修改。能够在接收时判断的错误立即返回；后台错误保留上传记录。失败不能生成半条素材、半个版本或覆盖已可用版本。界面在合适位置提供对应示例包入口，不展示 SQL、堆栈、SDK 或进程细节。

连续版本验收保留旧 Case ID 和执行身份；本次新增 32 条不会代替前次尚未跑完的 6 条媒体供应商 Case。部署后先新增/失败修复、再全量。付费 journal 每次使用新私有路径，保留原报告；原未决请求按原身份核对，不以重跑覆盖。
