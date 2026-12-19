# 内置编剧创作偏好的源能力补齐（实施中）

固定源 `prompt_registry._catalog/read_prompt_settings/save_prompt_settings` 将编剧
registry 中四个内置 Profile 暴露为只读选择，修改必须另存。小白此前只迁入文件及
core 读取函数，设置 API／界面没有内置选择，属于 M06 能力遗漏，需要补实现。

仍由原 API 鉴权及准入、`conversation_agent_settings.profile` JSON、原设置回执和
编剧任务快照承载；不增加服务、队列、表、个人常驻缓存或模型调用。内置引用采用
`{builtin, sha256}`，与原个人 `{profile_id, version}` 二选一，禁止混合形状。
四份发布随带文本启动时有界读取为只读常量，最多四份、每份 256 KiB，registry
最多 16 KiB；事务只查原策略／会话设置，不在事务内读文件或新增逐项 SQL。
新任务必须核验内置正文摘要，再将实际合成提示词保存到原不可变 input/session。
原任务恢复只用原冻结输入，不因内置文本升级换稿或重发模型。

| 边界 | 验收要求 |
| --- | --- |
| 普通 owner 读取 | 原鉴权后仅返回固定四项元信息；正文按准确名称／摘要单独读取 |
| 会话选择 | 原 owner、expected_revision、request_id 和功能开关；内置不占个人版本额度 |
| 旧名称／摘要／错误角色 | 明确拒绝新操作，不静默换默认；原重复请求先返回已提交回执 |
| 内置编辑 | 只读预览后另存个人版本，继续原对象上传预算及个人版本 CAS；不能改内置 |
| 草稿／未知保存 | 原五角色合计 2 MiB 边界，保存准确内置引用，沿原请求核对回执 |
| Worker 执行／恢复 | 新任务保存准确正文；设置变化、开关关闭、重启不改原模型输入 |

该变更只扩展本轮尚未上线的设置 JSON 协议，存量个人引用形状保持。部署与本轮整体
协议一起停写切换，不能单独上线前端。验证需包含真实 SQL／HTTP、实际 CLI 编剧输入
和 Chromium 选择／刷新／另存，控制模型与 HTTP 夹具明确区分真实供应商及容量验收。

## 已执行专项

- 修复前两个真实 HTTP／隔离 SQL 用例均失败，缺少内置入口；原日志
  `builtin-profiles-before.log` 保留。修复后设置领域、HTTP 和策略 24/24 通过
  （21.317 秒），没有跳过。验证包含四项列表、未登录／跨 owner、摘要过时、错误
  角色、混合引用、禁止覆盖、原请求重放、个人另存以及开关关闭。
- 后续加入发布版本变化的故障注入，确认旧回执仍可按原 request_id 返回，过时引用
  不能开始新操作。实际 DSH Tools→owner CLI→原模型账本（模型受控）→本地不可变
  session 验证完整内置正文、换选择后的冷工作目录读取及原任务改稿保持原提示词。
  最终编剧／HTTP／纯协议及策略 26/26 通过（27.192 秒），日志
  `builtin-profiles-final.log` 无资源警告。首次任务摘要断言忽略生成设置，修正测试为
  比较冻结的角色字段并核验 session 摘要，原失败记录 `builtin-profiles-writer.log` 保留。
- `check_agent_settings_client.cjs` 实际 Chromium 通过：四内置选择，读取不写入，
  未知保存／刷新沿原引用重试，清除本地草稿后从服务端恢复选择，预览不写个人版本，
  另存创建个人版本且不暗中切换选择；原角色草稿、分页、CAS、权限撤销、存储失败及
  合计 UTF-8 边界回归同时通过。HTTP 为明确受控 fixture，日志
  `builtin-profiles-browser.log`。

无新增 SQL 语句、锁或 Redis 键；选择仍走原账号→会话→设置／回执事务，内置省去
个人版本点查。正文预览属于原 API read 准入，最多返回一份固定文本；个人另存仍
占原传输名额。未将这些专项视为十万到达、真实云模型或线上发布通过。

初始化反查：API 在模块入口导入设置模块；DSH 和 Media 的 main 在开始领取任务前
调用 `runtime_config.validate`，其中导入 `agent_policy.validate_environment`，提前
加载固定发布文本；编剧 CLI 在 core 模块导入时加载。业务事务内的延迟导入只取得
已加载模块，不能把这四份文本扩展为按用户加载的常驻缓存。

两个浏览器场景已接入统一 runner：`RM-TODOS-BROWSER-001/002` 分别验证子任务
阶段时钟和设置草稿／内置偏好。实际 Chromium、受控同源 HTTP，逐场景执行路径、
请求次数和身份断言均采集；`todos-browser-acceptance.json` 为 2 passed、0 failed、
0 needs_review，不代表真实模型或整套端到端验收通过。
