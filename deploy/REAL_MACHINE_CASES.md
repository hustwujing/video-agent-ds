# 184 个真机 Case 集合

权威清单是 [`tests/real_machine_cases.json`](../tests/real_machine_cases.json)，由 `scripts/build_real_machine_manifest.py` 生成并强制校验：原有 61 条、新增 123 条、总计 184 条，Case ID 不重复。每条显式声明 `fidelity`；38 条 `end_to_end_no_mock` 由 12 条真实付费／沙箱、10 条 V3 阶段、12 条真实 HTTP 用户行为、3 条 V3 分布式导演扩展和 1 条部署 Chromium 主路径组成。付费 Case 未授权时 runner 记录 `skipped`，不能记成通过。

| 分组 | 数量 | 验证重点 |
| --- | ---: | --- |
| 原有真实 MySQL 调度 | 26 | 导演/媒体领取、准入、租约、账号和沙箱额度 |
| 最终结构与有界维护 | 7 | schema、备份恢复、软删除、usage 游标、SSE 配额 |
| 跨 Worker 接力 | 5 | 迟到回执、任务 ID 冲突、精确素材版本 |
| 多进程/TCP/信号故障 | 13 | SIGKILL、断链、Redis 丢通知、HTTP 迟到、维护屏障、Landlock |
| 原有 Chromium 契约 | 8 | 使用 stubbed API 验证分页、等待、SSE、恢复、媒体节点稳定和服务不可用文案 |
| 全游标真实 SQL | 1 | 所有可浏览列表无重复、无遗漏、无 OFFSET |
| 五类 10 万容量 | 1 | turns、media、events、materials、SSE |
| 新增媒体首次租约恢复 | 1 | admission 租约过期必须转换为 continuation |
| 正常复杂业务 | 8 | 根链路、幂等、后台任务并行、复制、长历史、原子 workspace |
| 多实例补充 | 4 | 同任务竞争、跨类别账号额度、取消竞争、投影 fail closed |
| SSE 补充 | 4 | namespace、过期回收、close/reap、跨 Limiter 对话额度 |
| 素材版本 | 7 | X/Y、软删除、撤销、引用交接、双 Indexer、SQLite 损坏恢复 |
| BOSS/媒体 | 5 | 字节往返、内容寻址、缺失、摘要错误、namespace |
| 压力边界 | 5 | 1 万 workspace、有界回收、分批删除、引用和确认卡上限 |
| 依赖异常 | 4 | Redis、检索、准入漂移、磁盘空间及用户提示 |
| 浏览器复杂 UX 契约 | 5 | 使用 stubbed API 验证后台返回、错误指导、混合媒体、组合游标、依赖恢复提示 |
| 错误素材 | 16 | ZIP、manifest、模板、角色、路径、JSON、权限和检索冲突 |
| 联网参考 | 3 | 候选确认、取消释放和 POST 精确审批 |
| 优先级协议 | 21 | MySQL/Redis/HTTP/真实进程下的缓存、续租、竞争与恢复 |
| 真实付费／沙箱矩阵 | 11 | V3 单／双角色、三镜批量额度边界、三镜逐镜成功、去重、取消、重启、中途改变想法，均核对任务身份和产物 |
| 用户素材真实付费重拍 | 1 | 用户视频和角色图绑定、上游回执和可解码结果 |
| V3 无 Mock 阶段 | 10 | Milvus、精确素材 view、预处理、FFmpeg、run-view、VLM、联网参考和远程剪辑 |
| 真实 HTTP 用户行为 | 12 | 普通／复杂正常请求、冲突／模糊／反悔、快速连发、附件错误、取消与重启恢复 |
| 部署 Chromium 主路径 | 1 | 登录、同源建会话、工作台发消息、DSH 回复、带 conversation URL 刷新恢复 |
| 终极十万到达 | 1 | 10 万真实 HTTP 身份、受控准入、Chromium、周转和清理 |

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
