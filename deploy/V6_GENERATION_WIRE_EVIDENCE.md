# V6 视频生成 CLI 安全证据

原 `updream.cli` / `updream.cli.params` 仅在 DEBUG 诊断流产生，宿主还会包装为 `cli.child`。INFO 部署下，准备好的 params 文件不能证明生成 CLI 实际调用；旧验收必须保留 needs_review，不能用最终视频补造这一过程证据。

## 事件和身份

`executor.default_updream_runner` 保持原 subprocess.run、660 秒超时和供应商账本路径。只对 `generate video` 追加观察：调用前读取实际 `--params-json`，确认命令 `--idempotency-key` 与原 telemetry request_key 相等；实际进程调用返回或 TimeoutExpired 后，再次核对原文件身份及字节 SHA。OSError 未启动没有 invoked 事件。文件改变、无法读取、超界或身份缺失只记录固定的 evidence_unavailable 原因，不改变生成结果、不重试。

INFO `updream.generate.invoked` 包含原 job/request_key、invocation_state（returned/timeout）、duration、generate_type、params_bytes、params_sha256、ref_images_count、ref_images_sha256 顺序数组和 ref_images_order_sha256。每个引用哈希是原字符串 UTF-8 SHA256；数组哈希是 `json.dumps(refs, ensure_ascii=False, separators=(',', ':')).encode()` 的 SHA256。params_sha256 是原参数文件完整字节 SHA，不是重新序列化结果，也不代表另外的 `--prompt` 命令参数。

宿主只转发 `run-generation` 中精确事件，子 job 必须与宿主本次 job 相等；输出 job 强制取宿主值。request_key/各 SHA 只接受 64 位小写十六进制，数字及枚举有界；忽略远端正文、命令、路径、URL、提示词、凭证和额外子身份。固定 evidence_unavailable 原因也保留在宿主。缺失合法身份不能产生可验收证据。

## 资源和恢复

每次视频 CLI 最多两次本地读取，合法参数文件最多 1 MiB，每次读取最多多一个哨兵字节以检测并发增长；拒绝符号链接和非普通文件，只读时使用 O_NONBLOCK 防止特殊文件阻塞。引用最多 32 项、单项最多 16 KiB；输出仅哈希，单次事件为几 KiB。有界元信息观察不增加 SQL、Redis、配置、网络、线程或提交次数。现有全局准入、未知账本、取消、原请求恢复和同角色配置不变；不是新增十万用户容量认证。

事件在子进程返回后产生，进程退出、宿主终止或日志丢失都可能缺证据。这种缺口必须 needs_review，不能把 prepared 当 invoked，也不能为补证据重放原生成。timeout 事件仅证明本地调用曾进入等待；不能作为 accepted，不能释放 unknown 占位。副作用判断仍由原供应商回执与持久账本负责。

## 验收和测试

`wire_evidence` 要求每个原 job/request_key 精确一条 invoked 和一条原 accepted，accepted task_id 必须匹配独立 SQL 原回执；实际事件与不可变 workspace 中原 params 的完整字节 SHA/长度、duration、generate_type、引用哈希和顺序逐项相等。只有准备文件、旧 DEBUG capture、未知/拒绝回执、timeout、缺失行 SHA、重复及错误身份都不能通过。不放宽供应商 completed 或独立媒体解码/时长门槛。

`tests/test_v6_generation_wire_observation.py` 用真实本地两层子进程运行 CLI 夹具并读取原参数，核对实际读取 SHA 与 INFO/宿主事件；覆盖超时、启动失败、参数变化、超界、敏感内容和身份/格式拒绝。该夹具不访问供应商、模型或生产 DB。`tests/test_v6_real_video_acceptance.py` 保留重复、原任务不一致和文件校验，补充 INFO 顺序哈希、unknown、参数变更及历史缺失反例。原实际受理任务不重发，45 秒真实供应商验收须在本修复发布后另行明确执行。

相邻 V3 套件发现两个此前已存在的旧断言：主导演审片提示仍要求旧文本，以及 ledger 调用断言遗漏已批准的 continuation=None。确认原函数/提示与本次 INFO 前提交相同后，只将测试同步为默认 L0、用户定向审片及准确 ledger 参数；保留同对话媒体串行、不声称并行、width/height 和持久账本断言。原失败日志与基线字节证明保留私有目录，没有修改生产行为迎合测试。

本轮 46 项组件/相邻回归通过，Python 编译、规范检查及 1185 条 SQL/DDL 门禁通过。无 SQL 变化证明见 [V6_GENERATION_WIRE_SQL_CONTEXT.json](db-audit/V6_GENERATION_WIRE_SQL_CONTEXT.json)。这是本地组件验证，不是供应商生成或线上完整过程通过；完整原日志及基线证明位于私有 `.data/source-migration/v6-reference-triage/`。
