# ai-tool V3 → 小白适配边界契约 Review

## 结论

本轮逐一复核小白直接调用源项目的所有边界。发现并修复两类真实组合缺口：`core.cli` 顶层误加载离线模板迁移模块导致 Landlock 拒绝，以及 `LocalCatalogProvider` 的在线候选注入／分页接口在源升级后被移除导致 `TypeError`。两者都不是源功能本身失败，而是小白适配层没有随源 API 同步。

关键门新增真实组合测试，禁止只用 Mock 掩盖接口漂移。未分类内部异常不再把通用 `execution_failed` 交给导演自由解释：只读工具返回稳定的“本次信息暂未读取完成”；写工具结果视为 unknown，禁止重复提交。

## 逐边界检查

| 小白边界 | 源入口 | 本轮检查 | 结论／测试 |
| --- | --- | --- | --- |
| 素材召回与 Fit Check | `core.catalog.LocalCatalogProvider` | 构造参数、search offset、详情、预设、返回字段 | 修复候选 documents 注入和 offset；真实 Milvus→Fit Check 测试 |
| 确定性核心子进程 | `core.cli` | 全部子命令、参数、JSON envelope、超时、Landlock allowlist | 183 项源回归；模板 importer/upgrader 改为命令内延迟导入 |
| DSH 工具 schema | `dsh-worker/tools.py` → core CLI／shared 领域函数 | 工具名、必填参数、类型、阶段、同步／异步语义 | `test_v3_distributed_adaptation` 与源 CLI wiring 通过 |
| 媒体 Worker 路由 | media kind → CLI command | reference、style frame、video read、generation、post、edit script | 源 183 项、主系统单测和真实付费矩阵覆盖 |
| UpDream 生成 | `core.executor` → `shared.provider` | accepted/pending/completed/unknown、幂等键、fallback | 修复 pending 误切 fallback；真实任务与 Worker 重启回归 |
| 视频理解／联网研究 | `core.video_read`、`core.web_research` → `shared.vision` | 模型网关、流式结构、超时、错误分类 | 不直连工作站密钥／Google；源回归通过 |
| 远程剪辑 | `core.remote_edit`、edit kit | 导出符号、参数、输入引用、结果注册、sandbox fencing | 真实 SQL/Tools、沙箱恢复与付费沙箱 Case |
| 工作区可移植性 | core run state ↔ `ObjectStore.snapshot(portable=True)` | 本地路径 token、精确素材版本、跨 Worker 恢复 | 路径可移植、旧缓存删除恢复、Landlock Case 通过 |
| 公开错误 | core／shared exception → MCP → DSH → 前端 | 内部类型、重试性、副作用、用户文案 | catalog 专用稳定错误；只读／写工具兜底分别为 retryable／unknown |

## 防回归要求

每次同步源项目后，对上述边界执行签名和真实组合测试。任何源构造函数、函数参数、CLI 参数、返回字段或异常类型变化，都必须更新迁移矩阵和适配测试；仅让源项目自己的单机测试通过不能视为小白迁移完成。
