# V6 浏览器原请求与清理证据

`tests/run_real_live_browser.py` / `tests/check_live_browser_user_flow.cjs` 保留 `live_browser_user_flow` 原 selector、真实 Chromium 注册和消息点击、实际页面会话、对话内容检查及重载断言。本次只修改验收入口，不修改产品、schema、供应商或 manifest，不把离线合同计为线上业务或过程通过。

## 真实页面与原身份

旧脚本按 URL 超时最多点击注册五次，无法排除第一次已提交。现只点击一次；页面内 mutation 由 Playwright `context.route` 在真正 `route.continue` 前持久保存原 method、URL、body、SHA、原消息 request_id 和实际尝试序号。拦截不重新发 HTTP，不替换页面 fetch，不用 API 模拟 UI。

新用户进入 studio 后，`frontend/studio.js` 的 `init` 已调用 `createLiveTab()` 创建会话。旧脚本又创建第二个会话，和精确账号清理的单会话约束冲突。现直接使用该次真实 bootstrap 创建回执中的唯一 cid，并核对 `activeTab().id`；禁止创建额外会话、猜测 cid 或枚举账号后选择任意会话。

只允许注册、原唯一会话创建、原 cid 消息、原 cid 删除和原 session logout 五个操作按序完成。未知提交、畸形/缺失回执、非预期状态、未保存意图或已确认操作重复调用均阻断。唯一重试许可是原请求收到明确 `503 + waiting=true` 后，同一 method/URL/body/request_id 最多六次尝试；不主动重试注册点击。页面发生其他自动重试时，拦截器在发送前拒绝。429、未知 5xx、transport unknown 不能取得重试许可。

消息 request_id 按当前 API 的 `[A-Za-z0-9_-]{8,80}` 检查，保留真实 UI `crypto.randomUUID()` / fallback 值；cid/turn_id 仍必须为 32 位小写十六进制。没有把 UI 原 ID 转换成新身份。

## 注册 201 与导航竞态

当前 `api.main.register` 调用 `shared.accounts.create`；后者在 `with db.tx()` 内插入账号及 session，离开上下文提交后才返回 owner_id，API 随后设置 Cookie 并返回 201。页面 `login.js` 仅检查 `res.ok` 就 `location.replace`，不读取 JSON body。导航可能使该原请求的 body 读取出现 `requestfailed`，因此不能把确切 201 推翻成未确认，也不能制造并未读到的 JSON 证据。

注册只在实际原 request 对象收到 201 响应头时记为 `headers_only`，保存状态、声明长度和 Content-Type 的投影及投影 SHA；不写 `response_bytes` 或 body SHA。迟到的 body/导航失败独立保存 `late_transport_failure`。没有收到 201 的断连仍为 unknown，停止后续会话创建。该 201 不替代 owner 验证：父进程仍按原 username 的唯一索引查询 owner，再交由既有精确清理协议核对原 owner/cid。

其余四类回执读取实际有界 JSON，并保存实际字节数与 SHA；create/message 必须包含准确 cid/turn_id。通过请求 `Accept-Encoding: identity` 避免压缩长度歧义，响应必须声明合法 Content-Length，最大 2 MiB；缺失/超界或实际长度不符均保留未知。没有通过读完大响应后的检查声称实现前置边界。

## 私有证据与进程上限

父进程先创建 DATA 下独占 0700 目录，保存 0600 `intent.json`：原随机 username/password、nonce、准确目录和 origin。它含凭据，只能私有保留，不得打印或提交。文件和目录均 fsync，失败发生在启动浏览器之前。子进程拒绝不匹配 nonce、符号链接、非当前 owner 或非私有目录。`requests.json` 最多 1 MiB，原请求最多 30 次、每条 body 最多 256 KiB；同目录原子替换及 fsync 失败后不允许发送。

父进程保留原 intent 字节并独立核对其 SHA、子 journal、五操作顺序、重试 body、原 cid/turn/request、三个 stdout receipt 的 nonce/username/cid。stdout 不成为单独的清理授权。Cookie、token 及其哈希不进入 stdout 或 telemetry；私有注册原 body 仅用于原任务对账。

子进程响应等待最多 60 秒，业务内部总计 230 秒；父进程从启动阶段计总墙钟 240 秒。stdout/stderr 各最多 1 MiB，每块至多 64 KiB，实际接收即写入独占私有文件、flush/fsync，超界只保存界内字节并停止子进程。退出/超时报告保存实际返回码、字节数及 SHA。受控终止先向原进程组发送 TERM，CJS 按原信号关闭浏览器，随后有界回收原进程组。超时/保存失败不重新创建账号、会话或消息。

未知/失败一律保留原会话，不调用清理 SQL。仅完整成功且原 journal 和回执一致时，父进程复用既有 `owned_case_cleanup.finish`：原会话删除后台 done、原 session 已 logout、准确 owner/cid/账号及无活动租约验证后归档。保留其最多 151 次唯一 cid 轮询、300 秒等待边界，不调用全局删除消费者。业务成功但清理失败输出 `business_passed=true, passed=false`；原异常优先，最终报告保存失败也不得掩盖它。

## 验证及范围

17 项新普通离线合同及原缺 cid 零 SQL 合同共 18 项通过。真实 Node 验证私有原字节、fsync 失败阻止发送、同 body 503 上限、unknown/已确认请求不重放和身份冲突；真实子进程验证超时、输出硬界及原 SHA。真实 Chromium 连接本机合成 UI/HTTP 夹具验证三个分支：

- 注册收到 201 后故意截断 body，实际迟到 `requestfailed` 被记录，原 201 保留；随后总共五次 mutation、唯一会话，原 UI 消息 UUID 和父校验通过。
- 注册未收到任何响应头即断连：一次原 POST，零会话创建、零清理，无重发。
- 原消息返回未知 500：总计三次 mutation，无 DELETE/logout，无重发，原现场保留。

这些只是浏览器传输和夹具合同，未连接真实 API/DSH、未调用 SQL/云/模型。首次普通测试的非 ASCII bytes 字面量、首轮真实 Chromium 注册 body 导航竞态，以及合成页面缺 UTF-8 声明导致的断言失败日志均私有保留，修正后重新验证，没有改掉线上业务断言或豁免原失败。

专用入口仍只有原 `SELECT id FROM accounts WHERE username=%s` 一条 SQL，其文本与原版本相同、仍走 username 唯一键；精确清理 SQL 复用既有 helper。本次没有新增或执行 SQL，不以源码相同冒充 EXPLAIN/实际状态测试。新增测试为普通组件回归，不改变真机清单。

```bash
PYTHONPATH=.:tests:dsh-worker .venv/bin/python -m unittest \
  tests.test_browser_case_journal \
  tests.check_owned_case_cleanup.CleanupContracts.test_browser_missing_cid_never_enumerates_or_deletes -v
```

提交部署后由统一 runner 只执行原 unit39 一次。需明确 `XIAOBAI_RUN_REAL_USER_CHAOS=1`、DATA、原正式 origin、NODE_PATH 和 CHROME_PATH；证据目录自动唯一，不接受旧目录恢复执行。API/DSH 角色日志及真实工具路径仍需外层采集；本入口没有虚构过程 hooks，最终业务 receipt 的 `process_acceptance` 明确保留 `needs_review`，不能因 UI 成功升级过程验收。
