# V6 分镜澄清、角色标签与参考提示

本项是针对性界面验证，不是全量真机、真实模型反问或搜索网站可用性验收。没有新云任务、生产 SQL 写入或服务重启；主线程统一提交和发布。

## 分镜标签为何未出现在已结束历史中

`shared/storyboards.py` 的 reserve/publish 把“分镜师正在设计分镜”“分镜师已提出待确认信息，主导演正在核对”“分镜师已完成方案，主导演正在整理”写为父轮次的持久 `turn.progress`。`frontend/studio.js` 的实际事件归约器将其显示为当前进度；`tool-line` 是另一种展示对象，不能由分镜执行日志推造。父轮次结束后清除临时进度，历史 API 为原事件补充 `_turn_status`，终态事件重放不再显示运行标签。该行为不是已完成分镜结果丢失。

2026-12-16 线上只读观察的自有真实分镜任务完成后，桌面 1360 和手机 390/320 均展示六张真实分镜卡及“待拍摄”，无横向溢出；只进行一次登录和 GET/HEAD。观察开始时任务已结束，所以分镜师工作中/完成整理标签均未观察到，不能补记为云真机覆盖。私有证据仍在 `.data/source-migration/v6-storyboard-browser/contract-readonly-20261216T0030/`，此前另一组六卡证据保留。

分镜的 `input-required` 是子 Agent 返回给主导演的状态。主导演可利用已有上下文调用原 task/revision 的 reply；需要用户决定时才通过已有 `ask_user(gate_type=clarify_choice)` 发卡。用户卡片响应经原 request_id/revision 进入主导演接续，不是浏览器直接调用分镜模型。本次浏览器验证不声称实际模型产生了 input-required 或主导演真实调用了 reply；这两项由独立真实工具/SQL/模型证据负责。

## 来源访问提示的最小产品修复

搜索可能完成并保留有效结果，但部分网站明确拒绝访问。原界面完成卡未读取 result.user_message，导致仅靠后续主导演说明。本次只对 `reference_discover`/`image_search`、`job.completed`、严格布尔 `partial_result=true` 且字符串 `user_message` 显示最多 1200 字符的既有 note，统一 HTML 转义。正常完成状态、失败 alert、取消说明、其他任务及无匹配结果不变；不展示原 warnings 或供应商正文，不增加按钮、请求或自动重搜。

字段存在于实际链路：`shared/discovery_diagnostics.py` 生成固定安全说明；`shared/business.py` 返回原 CLI result；`shared/research_selection.record_completion` 仅增补 research_groups，不删原字段；`shared/media.publish` 在事务内把完整 result 写入 `job.completed`；`api/history.decode` 保留 payload 并增补当前控制状态。因此 SSE 与历史恢复消费同一事实。相邻搜索专项另外验证真实隔离 SQL 的持久事件字段，本文件不把浏览器 fixture 当作该 SQL 证明。

网站拒绝应明确“部分参考来源暂时无法访问，不能据此判断没有匹配结果”，并给出参考链接、上传素材或补充作品名/版本等选择。真正无匹配保持 `no_reliable_result`，由主导演说明“暂未找到可靠参考”；不能伪造拒绝或把空结果说成成功搜到视频。

## 针对性测试与边界

- `tests/check_v6_storyboard_client.cjs`：真实 Chromium、受控 API/历史/SSE。验证三种分镜进度、运行中刷新、主导演统一署名与澄清、未知回复刷新后复用原 request/revision、父终态隐藏进度、取消 HTTP 回执不假终止、取消等待刷新、迟到进度不复活、剪辑师公开通报刷新及三种视口。浏览器写入只到受控 fixture：两次同一回复（首轮网络未知）、一次取消；零模型/SQL。
- `tests/check_v6_reference_message_client.cjs`：真实 Chromium、受控 API。验证 HTTP 412 对应安全说明、图片来源提示、纯文本转义与 1200 字符边界、正常/无匹配不冒充拒绝、主导演无匹配消息、取消/失败既有语义、原历史恢复和 390/320 布局；零写入/模型/SQL，不证明外站可用或模型遵循提示。
- 相邻回归：`tests/check_live_client.cjs`、`tests/check_v4_interactions_client.cjs`。使用随机 loopback ThreadingHTTPServer 托管真实前端；API 明确受控，不使用线上服务，结束回收服务和 Chromium。

私有执行记录在 `.data/source-migration/v6-storyboard-ui/`。分镜初轮 fixture 把选择动作错误声明为 confirm，实际协议是 select；修正测试预期后通过，初轮日志保留，没有修改产品来迎合测试。前端此次只增加四行判定和既有 note 赋值，无 SQL、配置、队列、SSE 周期或付费路径变化，不构成新容量认证。产品 JS 改动必须按现有流程发布新的不可变前端目录并核对实际 HTTP 字节，不能覆盖旧公开目录。

## 统一过程入口与登记准备

`tests/run_v6_browser_contracts.py` 每次只运行一个 selector。它创建随机 loopback 静态服务，最多 16 个请求线程、每连接 5 秒超时；Node/Chromium 单次总期限 120 秒、合并 stdout/stderr 上限 256 KiB，超时或超限不通过。子进程仅继承 PATH、NODE_PATH、CHROME_PATH、LANG，使用自有临时 HOME/TMPDIR，不继承生产密钥或代理。浏览器禁用 service worker，普通请求及 API 路由均先校验原 loopback origin，其他 origin 一律阻断并使断言失败。退出时回收原进程组、静态服务和临时目录；不自动重试。

已安装 Playwright 与 Chromium 的环境中，保留相应 NODE_PATH/CHROME_PATH 后执行：

```sh
.venv/bin/python tests/run_v6_browser_contracts.py v6_storyboard_browser_contract
.venv/bin/python tests/run_v6_browser_contracts.py v6_reference_source_notice_browser_contract
PYTHONPATH=.:tests .venv/bin/python -m unittest tests.test_v6_browser_contract_runner -v
```

两个 selector 的统一 `suite_command` 为 `tests/run_v6_browser_contracts.py`，`suite_args` 为各自 selector；候选稳定 ID 分别为 `RM-V6-STORYBOARD-BROWSER-001`、`RM-V6-REFERENCE-NOTICE-BROWSER-001`。主线程统一登记 manifest，本次不改生成器或公共清单。`POLICIES` 使用字面量提供精确策略：`agent_required=false`、`fidelity=browser_contract`，不存在真实 Agent 调用。DirectToolEvidence 的 `chromium_contract` 指向实际启动并等待完成的 Node/Chromium 子进程，不是假造业务工具；CJS 在实际原身份、重复提交和网络边界断言处输出带本次 execution_id 的观测，Python 再核对精确身份/数量并执行三项统一检查。最终 passed 摘要缺失这些原断言不能通过。

原 Node stdout/stderr 在 `.data/source-migration/v6-browser-contract-process/<execution_id>/node.stdout` 有界完整保留并计算 SHA，原字节转发外层采集器，未隐藏异常堆栈或改写旧报告。分镜故障是实际受控 route.abort：唯一 `fixture_reply_transport_aborted/browser_transport`、注入点 `original_clarification_reply`、`submit_count=1`；它在后端执行前中断，因此日志 side_effect_state=none，而浏览器按客户端传输未知保留原请求。后续显式重试仍断言原 request_id/revision/选择完全一致。该故障不能作为忽略其他网络错误的宽泛豁免。参考提示用例没有预期过程错误。

2026-12-16 独立 `run_unit` 使用私有双 selector manifest，结果为 **2 业务通过、2 过程通过、0 待核查**；分镜原观察错误 1 条精确匹配，参考提示错误 0 条，各有 2 条真实工具 start/end 事件。原外层 stdout 完整保存，分别为 5666/4698 字节，报告及 SHA 见 `.data/source-migration/v6-browser-contract-runner/first/`。6 项离线验证通过，覆盖缺失/重复/错身份、真实子进程非零退出原 stderr 保留、超时/超限失败、网络计数拒绝及静态服务端口回收；初轮测试自身未读完整 HTTP 响应导致 BrokenPipe，已修为有界完整读取后验证关闭，没有屏蔽服务器异常。

后端字段另由 `tests/test_v6_search_error_publication.py` 通过实际 loopback HTTP → 两类 media.claim/finish → conversation_events → api.history.decode，覆盖两种任务各自 412 与真实 200 空结果，共四情形；其私有记录为 `.data/source-migration/v6-search-user-errors/publication-final.log` 和 `publication-plans-final.json`。这证明持久消息字段到达真实历史 API，不证明网站云可用性或模型会按提示自动反问。上述浏览器过程通过也不替代真实主导演委派/reply 或十万用户容量认证。

### 检索部分可用时的提示

Media Worker 的检索 CLI 按原结果区分已有视频、仅有参考图与无候选。B 站要求额外验证时，明确部分请求受阻，
有候选仍可选择视频或查看已返回的图片，没有候选也不能推断不存在匹配。保留链接、上传、作品名和版本等操作。
同时存在详情拒绝和验证时优先说明验证，各项原始错误保留。DSH 接续、API 历史与前端沿用同一 user_message，
不重搜，不改确认、队列或付费协议。历史消息保留原文。回滚使用上一版本检索 CLI 即可。
