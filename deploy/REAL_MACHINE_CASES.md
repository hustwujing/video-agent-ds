# 1,453 个真机验收场景

[权威清单](../tests/real_machine_cases.json) 由 `scripts/build_real_machine_manifest.py` 生成。最初的 1,395 项中，保留原有 1,048 个 ID，增加 347 个，涉及源项目迁移的共 380 个。此后清单增至 1,453 项。[84 项重点场景](SOURCE_TODOS_CASES.md) 包含本轮 10 项无 Mock 端到端场景。清单数量不表示验收通过。付费场景未满足授权和预算条件时记为跳过。

| 证据分类 | 数量 | 边界 |
| --- | ---: | --- |
| `browser_contract` | 40 | 实际 Chromium，受控 HTTP/事件，不等于线上完整业务 |
| `end_to_end_no_mock` | 75 | 真实部署/云依赖链路；每条另注明导演、供应商及语义验收范围 |
| `isolated_capacity` | 2 | 十万实际 HTTP 到达、抽样浏览器及独立混合活动回收，受控执行器，不是供应商容量认证 |
| `real_dependency` | 186 | 隔离真实 SQL/文件/进程等，不能外推云依赖可用性 |
| `real_dependency_with_fault_injection` | 1150 | 受控故障及真实 SQL/文件/编译器等，外部替身明确标注 |

Mock 不再作为统一的“真机通过”证据。纯逻辑与定向故障注入可保留 Mock，但必须分别标记为 `real_dependency_with_fault_injection` 或普通单测；跨服务可用性只由无 Mock 端到端和真实依赖 Case 支撑。

## 云端工作流的待复核回执

`tests/run_real_v6_workflows.py` 在业务通过、内层判定待复核且存在未归属错误时，保留原证据，输出 `process_verdict=needs_review` 并以 3 退出。单独运行和外层执行都阻断放行。只有外层独立捕获未归属异常，且唯一用例、会话、回执、原始输出和各源完整性均符合要求，才将这个退出码识别为待复核。已确认的违规仍判失败。超时、其他退出码、缺失回执、重复回执和不匹配的身份都不能用该协议豁免。上传剪辑套件也按下述条件使用该协议，其余套件不使用。

`tests/run_real_upload_edit.py` 的落盘报告保持 passed 为综合结论。标准输出中的 passed 供外层读取业务结果，suite_passed 为综合结论。只有业务通过、自有测试账号归档和会话清理已受理、已归属错误为零且唯一问题为未归属异常时，才声明 cleanup_complete 和待复核回执并退出 3。执行器限定原命令和对应的上传、剪辑选择器，独立检查未归属异常与原回执。任何待复核仍阻断发布。原先已保存的异常堆栈仍按实际失败处理。

通过 test_real_edit_acceptance 用独立日志采集验证正常回执、错误归属、清理缺失、超时与异常退出。仅更新运行脚本和测试说明。核对任务、服务配置和 Nginx，备份原文件后同时发布脚本和执行器，不重启业务服务，无 SQL 或配额变化。回退须同步还原两端，不修改原始报告。

部署时同步验收脚本、外层判定及测试。使用原始采集摘要校验后在内存中验证新判定，禁止修改原始结果或重发业务请求。无产品服务、数据库、Redis、入口限额或部署拓扑变化。离线回归覆盖 `test_v6_workflow_acceptance` 和 `test_real_machine_collector`。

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

## 追源专项的独占测试

先在隔离测试目录配置数据库、进程证据目录和本机 Milvus。测试进程需要可新建及清理随机测试库的权限。不要把生产对象存储配置或线上数据目录传入测试。以下开关仅限测试进程。

- 十一条索引测试设置 `XIAOBAI_RUN_REAL_INCREMENTAL=1`。提供只读私有语料 `XIAOBAI_TEST_CATALOG_CORPUS` 和配套源查询结果 `XIAOBAI_TEST_CATALOG_REFERENCE`。单个场景可通过 `python tests/run_material_incremental_check.py <selector>` 复现。测试先落盘自有集合和别名的标识，再创建资源，清理后逐名复查。
- 混合活动设置 `XIAOBAI_RUN_MIXED_CAPACITY=1`，单独复现用 `python tests/check_mixed_capacity.py`，依赖同十万到达场景。两项容量测试不能重叠。
- 统一验收用 `python scripts/run_real_machine_cases.py --manifest <仅含所选稳定ID的清单> --only-exclusive --output <私有结果路径>`，每个清单保留原策略。单独运行的退出码不能替代统一验收。

### 隔离验证与故障归属

涉及优先级缓存的隔离套件应启动独立的本地 Redis，退出时回收。故障注入用例按选择器核对错误码、阶段、次数及原始请求身份。分镜截断、空内容和错误内容类型都要核对已完成状态，视频审核异常结束后再次查询要验证原占用，禁止重新发送。离线迁移校验应比对所有业务表，排除自动续租的维护锁表。

共享服务采集窗口中存在无法归属的异常时，保留原始证据并单列未通过项。业务断言成功不能替代过程验收。仅发布测试脚本和清单时核对文件范围、备份、任务与服务状态，无需重启运行中的服务。
