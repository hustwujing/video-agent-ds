# V6 检索来源错误展示

本次收尾目标是向用户诚实说明来源拒绝或部分结果，不以取得视频候选、恢复公共站点可用性为验收条件。没有公共端点探测、模型调用、生产 SQL 写入或新的业务任务。既有失败记录不改写、不豁免；本地受控验证不构成云服务可用性或主导演模型遵循证明。

## 原证据与修复

原参考任务保存了六条详情端点 HTTP 412；该事实仅覆盖 `/x/web-interface/view/detail`。WBI 引导、nav、视频／文章搜索以前存在非 200、API 非零和广泛异常直接返回空列表的路径；原记录不足以恢复这些端点的历史状态，不能把详情 412 推断为它们也返回 412。通用检索模型原请求已完成，已有 web scope 不应为取得候选而自动再请求或换路线。

`media_crawler` 将来源读取错误归入固定阶段与原因，保留实际 HTTP/API 有界数字；真实成功空数组仍是无匹配。匿名 nav 的 `-101` 与有效签名键组合维持可用。只捕获传输／解码／结构错误，取消、失租、未知模型副作用与其他运行异常继续抛出。原请求数、超时、响应字节上限、缓存和检索路由不扩张。

`discovery_diagnostics` 沿原最多 16 组警告与私有诊断预算，将来源错误变成安全 `user_message`；412 说明网站拒绝，429 说明频率受限，5xx 说明来源服务暂不可用。保留 `code=discovery_source_unavailable/phase=reference_research/retryable=false/side_effect_state=none`，来源只读失败不代表主模型请求没有副作用。无候选但有失败为 `search_incomplete`，真正空结果保持原 `no_reliable_result/no_image_found`。本地拼图／筛选失败使用未完成提示，不能冒称网站拒绝。

`shared.business` 只转发固定 `reference.search_outcome` 字段，使用宿主身份；HTTP/API 数字、阶段和原因均校验，不含 query、Cookie、URL、正文或子进程身份。CLI 的普通 INFO 配置仍能保留原 ERROR。没有新增 SQL、配置或表结构。

导演提示要求先说明 `user_message`，再展示可用候选；无候选可文字澄清或请用户提供链接／上传／补充名称版本，不自动重复模型请求或推进创作。前端配套直接展示 completed 的 reference_discover/image_search 部分结果安全提示，包括历史恢复；规则及浏览器证据见[用户界面专项](V6_STORYBOARD_UI.md)。提示不是仅供导演读取的隐藏字段。

## 恢复与边界

| 输入／故障 | 结果及后续 |
| --- | --- |
| HTTP 412/429/5xx、API 拒绝、无效结构 | 有界来源警告和可行动提示，保留其他候选，不授权重试 |
| code=0 且结果空数组 | 真实无匹配，无拒绝提示；可由导演说明暂无可靠参考 |
| Cancelled／LeaseLost／unknown | 原异常向上，无新的依赖分支或模型请求 |
| 私有诊断写入失败 | 原有 evidence_saved=false，不改变业务结果或授权 |
| 完成事件／刷新历史 | 同一原 job 的 partial_result/user_message/warnings 保留 |
| 原失败或未留存日志 | 保留原失败与证据缺口，不回填历史原因 |

## 实际验证

HTTP 与 CLI 回归属于独立组件验证。SQL 发布用例另补统一过程钩子并经外层独立采集通过，具体身份和有限证明范围见下一节；它不代表云搜索可用或导演模型端到端通过。

- `tests/test_v6_bilibili_search_outcomes.py`：10 项，真实自有 loopback HTTP；412/429/500/503、API 拒绝、真实空、匿名 nav、格式失败、取消／失租／unknown 原异常、详情 412、真实子进程 INFO 转发、主导演声明、本地错误不冒称来源拒绝。每个正常搜索的 SPI/nav/search 各一次；拒绝 nav 不发送 search。没有公共网络。
- 联跑既有 detail HTTP、search migration、CLI remote environment，共 **35 项通过，9.836s**。
- `tests/test_v6_search_error_publication.py`：1 项包含两 kind × 412／真实空共 **4 种情形**。自有随机 MySQL 库、原 media.claim/finish、真实事件表与 api.history.decode 精确核对原 job、结果与安全提示。自有 Redis 以实际 PID 验证并有界回收；数据库销毁只针对本次随机库。事件查询 `conversation_id/is_deleted` 使用 `ix_event_live`、ref、LIMIT 16，无 JOIN、N+1 或线上查询。四份实际 EXPLAIN 保存，估计 rows 为 2/4/6/8，不冒充规模压测。

命令：

```sh
PYTHONPATH=.:tests TMPDIR=$PWD/.data/source-migration/tmp .venv/bin/python -m unittest tests.test_v6_bilibili_search_outcomes tests.test_v6_reference_detail_http tests.test_v6_search_migration tests.test_cli_remote_environment -v
# 已按隔离规范加载测试库凭据后，显式限制 loopback 测试端口：
XIAOBAI_DB_HOST=127.0.0.1 XIAOBAI_DB_PORT=13307 XIAOBAI_REDIS_URL='' XIAOBAI_DATA=$PWD/.data/source-migration PYTHONPATH=.:tests:dsh-worker .venv/bin/python -m unittest tests.test_v6_search_error_publication -v
```

私有证据目录 `.data/source-migration/v6-search-user-errors/`，不提交：

| 文件 | SHA256 |
| --- | --- |
| targeted-final.log | 48d25b9fb61fcf6a0102b8ff54e349ae119ae6e3f0a4b278863354830cd10999 |
| publication-final.log | 233d27c0dfffff60584cf33788652d623f722e5217daf9b1542c9c0cbba51fca |
| publication-plans-final.json | 7dea060384ac72ade61ec7769ccce1a8491c91746fb934cf0cf09e8f9da89690 |

首轮 `publication.log` 保留：空 Redis 测试环境产生 priority.cache_update_failed；最终测试改为复用自有 Redis 生命周期后没有该错误。没有删除原报告或把预期 HTTP 412 诊断从日志里过滤。原真实任务仍按原证据判定。

## SQL 发布用例的统一过程验收

稳定 selector：`test_original_completion_persists_notice_and_history_preserves_it`。建议登记 ID `RM-V6-SEARCH-ERROR-PUBLICATION-001`，suite `tests/test_v6_search_error_publication.py`，suite_args 为 `SearchErrorPublication.test_original_completion_persists_notice_and_history_preserves_it`；fidelity 为 `real_dependency_with_fault_injection`，`agent_required=false`，phase 为 `execution`。公共 manifest 由集成者登记，本补丁未修改生成器。

`tests/v6_search_publication_hooks.py` 的 `EXPECTED_ERRORS` 为预先声明的精确策略：两次 `reference_source_unavailable/reference_metadata`，注入点 `owned_bilibili_search_http_412`，只匹配 `reference.search_outcome` 的 `http_status=412/retry_limit=0`。用例实际校验两条原日志的 event/code/phase/reason、注入点及准确原 job；任一额外错误、错误次数、身份不匹配都会失败，不按套件豁免。

DirectToolEvidence 包裹真实 HTTP 搜索、原 media.finish 和 history.decode，每种情形各三次调用，共 12 次／24 条工具开始结束记录。三项 assertion 实际检查：工具顺序与 SPI/nav/search 各四次；四个不同原 job 各仅一个完成事件；SQL 原 id/conversation/turn/owner 与历史结果一致。没有凭测试摘要补造调用，受控 HTTP 仅返回声明的 412 或成功空结果。

外层 `scripts.run_real_machine_cases.run_unit` 独立执行上述 selector，180 秒／1 MiB 硬上限，使用当前原始 stdout 保全入口：实际 1.973 秒、77 条记录、23,499 字节，无截断；业务 true、过程 passed、两条准确预期错误、零未解释错误。报告只证明该本地隔离依赖与故障路径，仍不证明主导演遵循或公共上游可用。

私有目录 `.data/source-migration/v6-search-publication-process/`：

| 文件 | SHA256／结论 |
| --- | --- |
| manifest.json | 单 selector 的实际登记建议，含精确策略 |
| final-process.json | aa9a70231ff47020c85e7cb1fe35224ad9efeae4878c3953a99b783d2d77b797 |
| raw/79a7044da4befe91dcf661371d1603dfabaece3b90bf74eafbc38ded04316119.stdout | 345bb65b9f6e44d8fe1e79647b5ddd55d8a148261962322f9b43aa9a7cd1bb88 |

`first-process.json` 的首次实际执行也通过并保留；此前 `runner.log` 记录私有 raw 目录未建立，子进程尚未启动，不是业务失败或被抹除的验收。两次实际执行均只写自己的随机库，均清理。原 35 项组件、4 情形 EXPLAIN 及无 hook 报告保留，不用新结果覆盖旧证据。

## 发布范围

受影响服务为媒体 CLI、媒体 Worker 的诊断转发、导演提示与前端任务提示；API 历史／事件写入路径未改，仅验证字段保留。共享诊断函数同时作用于图片检索，已覆盖泛化提示及真实完成发布。没有新池、逐候选 SQL 或付费请求；16 组警告、原有私有文件轮换／锁、6 秒和 2 MiB 搜索 GET 上限保持。本轮不重复十万到达压测，也不据组件测试宣称重新完成容量认证。

集成时检查共享文件 source-bound SQL 审查是否因非 SQL 函数／文件哈希变化需要精确重绑；不能全量刷新隐藏 SQL 变化。按原统一发布流程提交部署后，前端须发布新不可变目录。此次只完成工作树修复和针对性验证，未部署。
