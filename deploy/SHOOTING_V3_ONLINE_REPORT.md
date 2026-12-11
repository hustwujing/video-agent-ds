# 拍摄规则 V3 迁移、部署与线上验收报告

## 结论

ai-tool `experiment/video-agent-20261211@744439a9693f28f090b7d88bc9bbdfa88a6d4bc3` 已适配到小白分布式架构。V3 蓝图、角色声音、参考发现／拆镜、剧本门禁、阶段确认、生成／续查、Take、质检、后期和脚本剪辑均由小白的 MySQL 权威、BOSS 对象、Milvus 检索、租约、幂等账本和异步 Worker 承载。导演模型固定为 `hy4-flash`，没有用户／会话／实例级切换。

线上地址：

- 工作台：`http://updream-lab.bilibili.co/updream-video-agent-ds/`
- 素材馆：`http://updream-lab.bilibili.co/updream-video-agent-ds/library.html`

## 数据迁移

迁移在全部写服务停止、维护屏障生效后执行。第一次演练在数据库发布前因应用账号缺少 DDL 权限停止；权威 revision 未变化，候选 BOSS 对象未引用。迁移入口随后改为“快照后立即验证 DDL 权限，再上传候选包”，并使用专用迁移账号从新备份目录完整重跑。

| 项目 | 结果 |
| --- | ---: |
| 迁移前 revision | 165 |
| 迁移后 revision | 166 |
| 迁移前当前素材 | 277 |
| 迁移后当前素材 | 278 |
| 当前蓝图 | 11，全部 `template.blueprint/v3` |
| 角色／小队／共享包 | 263 / 2 / 2 |
| Milvus 搜索文档 | 292 |
| 释放旧对话素材引用 | 189 |
| 失效旧待确认卡 | 9 |
| 清除旧 checkpoint/active run 的对话 | 256 |
| 数据库备份 SHA-256 | `26eca1ba356e0b5b4b45bcf7f60339263e28caa511440006717da106f3f70137` |

素材 ID、业务 key、owner、ctime、历史不可变版本、消息、事件、资产和 workspace 均保留。旧运行协议 checkpoint、active run、待确认项和旧对话素材固定引用按直切方案失效。BOSS 原件未删除。

## 分布式部署

- 两个相同配置的 Indexer 已追平 revision 166：一个 leader、一个 standby，collection `xiaobai_materials_s1_r166_a9fbc12ee8b0ff97855f16ad`，292 文档。
- 2 API、3 DSH、2 generation Worker、2 edit Worker、model gateway 均 active。
- 3 个 DSH Worker 各 4 个 Harness，共 12 个；固定模型配置位于各节点本地配置副本。
- 素材详情线上显示 9/9 业务进程同步、2/2 Indexer 在线。
- 前端通过不可变目录发布，Nginx `-t` 和 reload 通过；静态资源不依赖 API 生命周期。
- `XIAOBAI_DATA` 现在拒绝系统盘和已知共享文件系统；API/DSH/媒体 Worker 缺少对象桶时拒绝启动。配置、SQLite、缓存、锁、日志、workspace 和前端目录均节点本地，跨机只共享 MySQL、BOSS/S3、Milvus、Redis。

## 源项目适配决策

源 Demo 是产品规格，小白是在线分布式实现。GUI／Extension／CLI 的意图被迁到小白前端、DSH 工具和 Worker，不保留第二套权威。唯一明确不迁移的能力是导演模型按会话切换，因为用户确认上线模型必须固定。

素材馆是源项目没有的小白独有承载面。V3 同步更新了严格入库、示例包、错误提示、检索文档、详情能力、版本历史、权限、下载和逐服务同步；长期迁移规范已要求以后每次源 schema 变化都复审这些页面和协议。

逐能力决策见 `DEMO_DISTRIBUTED_MIGRATION_MATRIX.md`，逐适配边界检查见 `SOURCE_V3_ADAPTER_CONTRACT_REVIEW.md`，无共享文件审计见 `NO_SHARED_FILES_AUDIT.md`。

## 检索问题与修复

上线验收发现两项独立问题：

1. 旧应用门把 20 QPS／8 并发分给 2 API + 3 DSH，且没有突发；单个用户一轮内连续查模板、角色、预设也会被拒绝。
2. 源项目更新移除了 `LocalCatalogProvider(documents=...)` 和 `offset`，小白适配层仍调用旧接口，真实 DSH 检索稳定抛 `TypeError`；通用错误又被导演错误解释成平台持续故障。

修复后，Milvus collection 指针每进程缓存 2 秒，MySQL 仍为权威；集群配置为持续 1000 QPS、突发 250、并发 64。线上单账号连续 30 次搜索全部 200；32 并发 1000 次达到 1141.3 QPS、错误 0、P95 40.70ms；64 并发 2000 次达到 1595.7 QPS、错误 0、P95 75.61ms。真实 DSH 工具查询“手指舞”已返回 `bp_gesture_control_dance`，详情、分页和预设契约均通过。

内部适配异常现在被记录为诊断，但只读工具对模型返回稳定、可重试的“本次信息暂未读取完成”；写工具异常按 unknown 处理，禁止重复提交。导演不得自行宣称 Milvus、数据库或整个平台持续故障。

## 生成幂等问题与修复

首个手势控舞付费 Case 暴露 `PROVIDER_PENDING` 被源执行器误分类为路由失败，导致同一镜头创建 3 个上游任务。修复后 pending／collection pending 只查询原 task_id，不切 fallback；已有成功 Take 时仍会把同 job 的历史 accepted 尝试逐个对账到终态，但绝不创建新提交。

修复通过滚动重启 generation Worker 验证：原 3 个 task 全部收敛为 completed，没有第 4 个提交，job 正常交付。后续海水过滤器、用户上传重拍、单角色、批量、去重、取消、改变想法和 Worker 重启 Case均符合一个业务动作对应一个持久 provider 身份的预期。

随后从干净前置条件重跑原手势控舞失败 Case，只产生 1 个 provider task，输出 720×1280、4.875 秒、117 帧包且可解码；同批海水过滤器复核也只有 1 个 provider task并通过。

## 测试结果

| 验证 | 结果 |
| --- | ---: |
| ai-tool 源适配完整回归 | 183/183 |
| 小白普通单测 | 154/154 |
| SQL／DDL 逐语句审计 | 707/707，pending 0 |
| V3 源素材校验 | 9 蓝图、133 角色／小队、19 干编译，0 错误 |
| 真机 manifest | 181 条：61 原有 + 120 新增 |
| 真机累计结果 | 181/181 通过；其中 35 条端到端无 Mock |
| V3 适配阶段 | 10/10 无 Mock 通过 |
| 真实 HTTP 用户行为 | 12/12 通过，峰值 4 并行 |
| 部署 Chromium 普通主路径 | 1/1 通过，刷新后历史恢复 |
| 终极十万到达 | 100000 响应，3 受理、99997 受控 503、传输错误 0、4 Chromium 页面、资源计数归零 |
| 真实付费／真实沙箱 | 12/12 通过 |
| 分布式交接 | 5/5 通过 |
| 真实进程／TCP 故障 | 13/13 通过 |

12 条付费／真实沙箱覆盖：V3 手势控舞、海水过滤器双角色、用户视频+角色图重拍、海水过滤器单角色、Trouble Maker 三镜批量额度边界、Trouble Maker 三镜逐镜成功、重复确认去重、受理后取消、generation Worker 中途重启、生成中改变想法、edit Worker 中途重启、剪辑中追加 revision。具体产物与任务身份见 `REAL_MATERIAL_SHOOT_VALIDATION.json` 和 `FULL_REAL_MACHINE_REPORT_20261212.md`。

并行 runner 默认串行遇错即停，也支持有界并发。独立 Case 实测峰值 4 并行；服务重启和全局故障 Case标记 exclusive，在普通并行组完成后单独执行。并行失败不会取消已启动 Case，报告保留时间重叠、最终状态和清理结果。

## 故障与回归记录

- Landlock 测试工作树 venv 越界：改为同构本地 venv，13 条故障 suite 通过，未放宽权限。
- 两条旧 Case 依赖旧素材读取和固定删除表数：更新到 V3 精确 view／持久游标，扩展 suite 56/56。
- 十万 Case缺 Playwright 路径：补齐环境后从新隔离库完整重跑通过。
- V3 内部 CLI 顶层加载离线模板升级器：改为命令内延迟导入，普通 plan 不读取无关脚本。
- 付费矩阵 Trouble Maker误套海水过滤器断言：修正 Case路由，未产生付费提交；失败 selector 重跑通过。
- 剪辑改需求 Case错误要求清空审计 sandbox_id：改为检查 phase=done 且 allocation 账本 retired，revision 1/execution revision 1 通过。
- catalog 真实组合缺口与错误误报：补候选注入、offset、详情、预设和稳定异常边界；源 183、小白 143、真实 DSH 工具通过。
- BOSS 视频输入误放在 workspace 根，被 CLI 第二道路径安全校验拒绝：视频理解／参考分析统一放入会话隔离的 `runs/_inputs`，Landlock 权限未放宽。
- 参考检索／分析的网关凭证传递写在无法进入的分支里：改为显式 `REMOTE_MEDIA` 集合，真实联网检索返回 3 个候选。
- 参考检索真实执行已成功，但结果解释的 `OPERATIONS` 漏了三个 V3 类型，导致成功结果被 `KeyError` 误判为失败：已补齐参考检索、参考分析和参考帧提取，并增加全集合契约。
- run-view 旧调用传了源 V3 已删的第二个位置参数：适配回调契约后，真实 BOSS 恢复、Landlock CLI 和可读镜头通过。
- 部署同步首次未排除 Git worktree 的 `.venv` 符号链接，rsync 中止并使 edit-worker 运行环境不完整：当场停止发布结论，从同版本本地 venv 恢复依赖并核对导入，后续同步固定排除 `.venv/.w/.data/.git`；用户数据与配置未受影响。
- 旧 `RM-HANDOFF-004` Mock 了素材包租用，无法发现 BOSS／缓存边界问题：已改为真实上传两个同 slug 异类型包，经 BOSS、SHA、SQLite cache、下载解包和对话版本路由，完整 handoff suite 5/5 通过。
- 旧 13 条 Chromium Case 实际以 `route.fulfill` 替换整个 API：现在标记为 `browser_contract`，另增 `live_browser_user_flow` 穿过真实 Nginx/API/DSH，普通消息和带 conversation URL 刷新恢复通过。

所有测试账号、对话、任务、引用和对象输入均按 Case清理；运行中任务、活动素材引用和测试队列计数最终为零。历史审计 ID、不可变 BOSS 对象和数据库备份按恢复要求保留。
