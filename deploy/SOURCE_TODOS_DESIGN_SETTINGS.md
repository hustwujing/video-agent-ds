# 图片规格与角色定妆的源能力补齐（实施中）

逐函数回查发现源 `orchestration/ref_compiler._apply_design_settings`、
`patches/registry.handle_image_settings_patch` 和
`execution/route_policy.build_design_route_params/_guard_character_backdrop`
原先尚未完整接入小白：独立图片画幅／分辨率／质量未进入真实提交，角色定妆的纯背景规则
也缺失。进一步核对源 GUI 的 `drawers.renderSettings`/`protocol.buildSettingsPatch`，
确认图片确认卡上的修改入口同样需要补齐。以下实现覆盖 M09/M10/M14 的该项缺口，
不能将整个模块或后续真实供应商／容量／线上验收提前记为通过。

## 架构与授权边界

- 在现有 core 编译／patch 中增加纯计算模块，沿原 DSH Tools→CLI→工作区 CAS→
  `generation_scope.sync` 发布；不增加服务、队列、SQL 表、远程调用或每用户缓存。
- 显式图片参数与默认标记保存于原 design 条目，进入原付费目标摘要。新方案、新增／
  修改设计图及原生 `image_settings` patch 使用同一套白名单和默认规则。
- 人物单图默认 3:4，多视图 16:9；场景等沿方案画幅。用户显式画幅保留；默认分辨率／
  质量继续采用冻结的模型路由。只有 lead/supporting 角色定妆适用纯背景规范，明确
  场景、道具、关键帧、群像等设计保持原意；显式深色、透明等纯背景不能被浅色默认覆盖。
- 新申请图片／视频付费确认前，在原计划发布路径规范化尚未完成的旧设计图。变化必须
  先进入新工作区及 SQL 目标摘要，失效受影响旧确认，再报价；禁止在付费提交时暗改
  已批准正文。原媒体任务仍阻止计划改写，旧 accepted/unknown/待回收请求沿原身份恢复。
- 执行器仅将已冻结的逐图参数映射到原路由字段；原 provider 账本、幂等、租约与对账
  保持不变。原 Take／已完成设计、外部请求记录不因规格补齐被覆盖或删除。
- 原确认卡提供画幅／分辨率／模型支持的画质设置，逐项显示真实路由参数；混合画幅
  不伪装成方案总画幅。不支持 quality 的路由不展示可调画质。
- 浏览器沿 `BackendAdapter.action`→原 `studio-actions`→DSH `studio_action` 提交，
  请求只包含原 approval_id 及参数，目标 ID 从原 SQL scope 读取。原卡必须 pending，
  编译前及发布事务再次核对；用户已拒绝／已批准或其他编辑使卡片失效时拒绝旧发布。
  发布使旧卡失效后再申请新报价，保存操作不能隐式批准或派发生成任务。
- 每会话图片设置草稿序列化最多 8192 字符，以卡片 ID 分开保存；容量不足保留原草稿
  并拒绝覆盖。发出前持久化原 request_id、run_id 和 updates；网络未知／页面刷新后
  只能手动重试原请求，不能修改未知请求的正文。卡片结束清理对应草稿，其他卡片保留。
  操作仍通过原 API 请求预算和有界状态查询，不新增轮询服务或 SSE 连接。

## 跨服务与查询审查

| 小白落点 | 变化与约束 |
| --- | --- |
| core 编译／执行 CLI | `design_settings` 纯计算；创建、patch、旧稿规范化及 dry-run／真实执行共用冻结参数 |
| DSH Tools | 原 plan 工作区 CAS 和 scope 发布；两次额外的 approval 唯一键点查只发生在修改确认卡时，每次最多一行，先持父会话锁，锁顺序与原决定接口一致 |
| API | 沿已有 Studio route、owner、active_run、队列准入及 `turns.uk_turn_dedupe`；同 ID 同正文返回原 turn，不同正文 409 |
| 前端／历史 | 原确认卡增量渲染、原请求和本地有界草稿；新报价须显式确认；不可变静态发布仍为上线门槛 |
| MySQL／Redis／Media／Indexer／网关 | 无新增表、队列、Redis 键、模型请求或后台进程；原容量与 lease／revision／provider 身份保持 |

编译和对象传输继续在事务外；未完成设计遍历受 `GENERATION_SCOPE_TARGET_LIMIT` 限制。
图片报价明细仅从已有 CLI dry-run 结果提取公开规格，不为每张图片增加 SQL 或远程查询。
图片设置协议随整轮代码一起发布；旧待生成稿在申请确认前先原子规范化，已完成及原
active_task_id 条目保留。修改发布后、新卡创建前退出时旧授权保持失效，恢复只能重新
请求当前报价，不能利用旧卡派发或重复生成。

## 恢复与验证矩阵

| 场景 | 必须验证 |
| --- | --- |
| 创建／修改图片 | 参数进入实际 CLI 方案、报价范围及供应商参数；错误参数发布前拒绝 |
| 默认／显式覆盖 | 改方案画幅只影响未完成且使用默认的非人物设计；显式及人物规格保留 |
| 批量设置 | 精确 design_ids；已完成／禁用的显式目标拒绝，未指定时只处理合格目标 |
| 定妆背景 | 清理实景背景，保留显式纯背景和素材绑定；反复编译不能叠加提示词 |
| 旧稿再次申请确认 | 先规范化并发布准确范围；不能复用不匹配的旧付费授权 |
| 失败／取消／失租／并发 | 原工作区 CAS 与租约拒绝发布；不得创建供应商请求 |
| 已受理请求恢复 | 不读取当前模型替换原路由、不重发、不覆盖旧 Take 的真实输入 |

## 当前专项证据

- 纯编译／真实执行器配受控 provider、生成设置、raw prompt 及浏览器验收器回归：
  `image-settings-regression.log`，23/23。先前 15 项回归记录保留。
- 隔离 SQL、真实 CLI、原不可变对象与冷 Worker：四项 6.739 秒通过；另加原 API
  跨 owner／重复请求／相同 ID 不同正文验证，修正测试查询为原 dedupe_key 后
  `image-settings-tools-api-fixed.log` 一项 1.924 秒通过。首轮错误阶段及错误列名的
  失败日志均保留，不能省略或伪称首轮全通过。
- Chromium 已实际断开一次提交，检查刷新恢复、同请求重试、双击、重新报价前零
  付费确认、320/390 宽度及模型固定画质；原始日志 `image-settings-browser-second.log`。
  多卡草稿隔离追加回归通过，日志 `image-settings-browser-multicard.log`。

上述使用隔离依赖和受控 HTTP／provider；未调用真实供应商，不代表十万到达容量或
生产发布。源的 Take 实际提示词历史和完整视频规格编辑仍须继续逐项补齐和验证。

上述为本次补齐的实施约束；专项、统一过程验收和真实供应商结果需分别记录，未执行
项不能以代码存在或静态比对判通过。整轮协议与容量验收完成后一起发布。

统一过程验收：`image-settings-acceptance.json` 首轮 4 passed、1 failed、1 not_run；失败来自遗漏了错误分辨率所触发的实际 CLI exit=1 证据声明，并非业务断言失败。测试现显式断言原 `OperationError.invalid_input` 与参数名，白名单仅允许该 selector 的一次 exit=1。`image-settings-acceptance-fixed.json` 只复跑失败项及未执行浏览器，2 passed、0 needs_review；其余四项沿用原证据。另追加重复 design_ids 拒绝，最终 14 项纯逻辑／验收器回归通过。上述六个 case 分别为 RM-TODOS-IMAGE-SETTINGS-001～005 与 RM-TODOS-BROWSER-003。

## 视频设置和恢复矩阵

固定源 gui/public/js/drawers.js 的 renderSettings 和 protocol.js 的
settingsSnapshot、buildSettingsPatch 对应小白原审批卡。全片画幅、分辨率沿 budget，
卡内待拍镜头时长、声音沿 shot_refs。原 batch 一次编译和一次发布，绑定 SQL 原卡，
只开放 smoke 与 batch。规格取原视频模型支持的交集。用户可重新选择各镜原值。

| 情况 | 预期行为 |
| --- | --- |
| 越权、原卡失效、错域、已完成或存在活动任务 | 复用原 owner、审批与发布校验，不发布 |
| 全片和逐镜修改同时提交 | 原编译器校验全部操作后再发布，目标仅来自原 scope |
| 变更剧本摘要或原继承失效 | 只创建新剧本确认卡，确认后再由导演申请付费确认 |
| 剧本仍有效 | 重新按原镜头集合报价，不能触发付费任务 |
| 重复请求、网络超时、刷新、取消与租约变化 | 原草稿与 request_id，原 turn 幂等，发布时原租约和工作区 CAS，旧确认不能消费 |
| 发布后重启 | 恢复 SQL 最新确认状态，缺失后续卡片可重新请求确认，不能重放付费生成 |

沿用上述跨服务预算，无新增表或外部请求类型。修改后读取 creative_plans 按会话与
run 唯一点查一行，创建卡片仍在原事务复核当前版本。既有 Take 和原授权记录保留。

### 报价卡专项验收

私有报告 `video-settings-acceptance.json` 覆盖图片五项、视频三项 SQL 与 CLI 用例，
以及两项 Chromium 用例，10 项通过。逐镜时长和声音隔离、全片设置重报、剧本修改
再确认、越权与过期请求、窄屏、刷新、双击和中断重放均在原确认工作流内验证。
没有创建生成任务。真实付费链路另行验收。
