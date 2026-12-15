# V6 无消息 Python 异常的诊断分类

本修订只细化 `shared/sandbox_issues.py::python_issue` 的诊断识别。原 Codex 剪辑的三次脚本错误和该 Case 的 failed 结论保留；未重新执行任务、调用模型或供应商，也不改变任务终态、重试额度及过程验收规则。

## 已确认原因

Python 的无消息异常以 `AssertionError` 等完整类型名结束，不一定有冒号。旧解析器强制要求冒号，因此真实 `verify_edit.py` 的三次断言失败只返回通用 `script_command_failed`，丢失可安全公开的异常类别和脚本行号。原非零退出码、私有错误栈及累计次数均已正确保留，问题不是漏记失败。

解析器现在同时识别带冒号的原格式和无冒号完整类型名。无冒号格式必须具有当前 traceback 或有效栈帧上下文；shell 输出中的普通同名单词不构成 Python 证据。只接受已有异常白名单，最后异常为未知类型时不回退到先前类型。每条异常只从其当前栈块提取有界行号，继续优先实际沙箱脚本位置；最新 traceback 在异常名之前截断时保留通用失败。

公开字段仍只有原错误码、固定中文类别及数值行号，不包含原消息、路径、源代码或变量值。私有诊断沿原脱敏和 2 KiB/哈希预算保留原消息与栈尾；不扩展采集内容，也不修改已持久化的历史错误。

## 影响和恢复

共同调用者为沙箱 runtime 的代码工具和原生 Claude/Codex 错误适配，以及历史原生脚本诊断 `shared/edit_diagnostics.py`。新增运行时 bundle 使用修订解析器；已下发的在途 bundle 不替换。宿主继续接收原诊断字段，不新增协议、配置、后台任务、数据库或 Redis 操作。

该共享模块仅导入 `hashlib/re`，修改范围没有 SQL、远程 I/O、线程或重试。解析继续使用原 65536 字符尾部边界和有界文件/行号匹配，时间及内存随该固定边界受限。调用者的事务、租约、游标和错误累计逻辑未修改；没有需要 EXPLAIN 的新语句，不将纯函数验证冒充容量压测。

## 验证

- `tests/test_sandbox_issues.py`：8 项；覆盖所有已有白名单异常带消息/无消息、shell 误判、长输出和截断、异常链、未知类型、路径脱敏后的行号、公开字段不泄漏、原 timeout/command_missing 优先级。
- `tests/check_code_tool_diagnostics.py`：原 8 项真实本地 MCP/子进程回归，文件与既有真机身份均未增加。
- `tests/test_bare_python_mcp.py`：1 项独立普通组件测试，复用自有本地 MCP 夹具验证裸 AssertionError、裸 ValueError、带消息 AssertionError，检查原 exit=1、原栈和行号。该方法不登记真机身份、不提供统一过程 claim，不因真实子进程退出符合预期就称为真机 Case 通过。
- `tests/check_edit_failure_diagnostics.py::EditFailureProcesses`：4 项真实本地历史脚本诊断，验证共享解析器的既有调用者。
- 三份原 Codex stderr 按保存的 SHA 验证后只做纯函数重判，得到 `AssertionError` 与原第 39、38、48 行，原消息和栈字节不变。新公开提示为固定“脚本的数据检查未通过（第 N 行）”；原 Case 不回填为通过。

所有日志与原始失败证据保留于私有 `.data/source-migration/`，不提交业务数据或日志。manifest、产品状态机和验收政策均未修改。
