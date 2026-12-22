# Project workflow

## Engineering contract

- 按[开发与验收顺序](docs/standards/12-testing-release.md#开发与验收顺序)推进。开发全程按规范实施，全部开发完成后独立复审最终变更，复审收口后才进入真机验收。先跑新增、原失败和受影响用例并修复，再回归剩余历史用例。主任务和并行子任务遵循同一阶段。

- 修改代码前先阅读 [编码规范](docs/CODING_STANDARDS.md)，再阅读与改动主题对应的分章和检查清单。规范中的“必须／禁止”是新代码和被修改代码的合并门槛；“现状债务”不得被复制到新实现。
- 分布式状态机、数据库结构、队列、外部副作用、配置项、用户错误和进度阶段的变更，必须同步更新对应规范、测试和部署文档。代码与规范不一致时不得只改其一后宣称完成。
- Review 不能只看单次成功路径；必须检查租约过期、进程退出、重复请求、迟到回执、取消、超时、重试、回滚和多实例并发。
- 所有升级维护以“10 万用户同时到达、容量内分批准入并持续完成任务”为容量目标；逻辑、SQL、Redis、配置和依赖变更都必须证明跨服务契约、入口并发控制和有界资源不退化。遵守[全局维护原则](docs/CODING_STANDARDS.md#全局维护原则与十万用户容量目标)，不得把十万条数据或仅配置限额当作十万用户并发验证。
- 所有列表必须有服务端边界；所有远程调用必须有超时；所有可能产生副作用的重试必须先证明幂等或完成原任务对账。
- 数据库变更使用 [数据库变更清单](docs/checklists/database-change.md)，发布使用 [部署清单](docs/checklists/deployment.md)，普通改动使用 [Code Review 清单](docs/checklists/code-review.md)。
- 新任务、子 Agent、依赖图或供应商链路必须先完成[任务扩展检查清单](docs/checklists/task-extension.md)的设计与恢复矩阵；所有真机 Case 同时验收过程日志和实际工具路径，证据缺失不得算通过。
- 新增、变更或下架图片／视频供应商、模型及路线（含纯配置）必须遵守[多 Provider 媒体生成规范](docs/standards/13-media-providers.md)，按[模型探测清单](docs/checklists/model-probing.md)和[供应商接入清单](docs/checklists/provider-integration.md)逐路线记录实测范围、恢复矩阵和启用证据。
- 用户积分、计价与交付变更须遵守[积分结算规范](docs/standards/14-credit-settlement.md)，完成[积分接入清单](docs/checklists/credit-integration.md)与[故障恢复验收](docs/checklists/credit-fault-recovery.md)，独立核实用户账本和供应商成本。
- 各服务与组件的补充约束见 [目录索引](docs/CODING_STANDARDS.md#服务与组件补充约束)。修改某目录前读取其中的 `AGENTS.md`；跨目录变更同时检查相关补充约束。补充文件只写领域差异，不复制或自行放宽公共红线。

用户要求：本项目每次修改完成后，执行验证、提交并推送 GitHub，然后部署并验证线上结果；无需重复确认。

- 所有同类型服务配置必须完全相同。不得设置实例编号、实例专属阈值或按编号分配余数。每个实例按集群总量除以部署数向下取整，未分配余量保留。
- GitHub：https://github.com/hustwujing/video-agent-ds；Git 工作目录 `/data3/wujing02/video-agent-ds`。
- 线上目录 `/data/wujing02/updream-video-agent-ds` 与 `/data3/wujing02/updream-video-agent-ds` 指向同一文件，Git 工作目录独立。
- 部署前检查任务、备份配置、执行兼容迁移和 Nginx 检查；部署后验证服务与实际配置。
- 前端修改须用 scripts/publish_frontend.py 发布到新的不可变公开目录，再更新 XIAOBAI_INGRESS_FRONTEND_ROOT 并渲染、检查、重载 Nginx。首页与 CSS/JS 由 Nginx 独立服务，不能重新挂到 API 业务限额或重启生命周期上。
- 不提交 `.data/`、凭证、用户数据及日志。
