# Claude 原生回执本地协议验收

`tests/check_claude_native_receipts.py::ClaudeNativeReceipts.test_real_claude_native_receipt_matrix` 是一个独立协议 Case。它真正启动 Python bootstrap，通过当前 `sandbox-runtime/runner.py::native` 的原 Popen 启动自有可执行文件；后者按 Claude stream-json 协议输出受控事件。没有 patch Popen，没有运行已安装 Claude CLI、真实模型、供应商或云任务，不能据此宣称云端可用。

12 个固定场景分别验证：省略 is_error 且没有 content 的完整 tool_result、显式 false、显式 true、字符串/整数形式的非法 is_error、非法 status 类型、running 后 completed、failed 状态、status/is_error 冲突、未知 status、完全缺回执、只有 running。成功和失败闭合原 call；非法回执终态为 unknown；运行中及缺回执保持 open，summary 必须 unknown。running→completed 场景在中间插入另一真实工具开始事件，以原 sequence 验证前一个调用没有提前闭合。

每个场景都有真实 stdin 消费与原生可执行进程 PID/父 PID 回执，只执行一次。原 tool_use_id、execution_id、revision=2、sequence、Journal 计数、失败 issue、敏感输入不进入公开工具日志均逐项断言。Journal 原字节、输入事件、合并进程 stdout、native stderr 和 SHA 保存在独立 0700 私有目录 `.data/source-migration/claude-native-receipts/<execution_id>/`，不改历史证据。

过程 hook 包围实际 native 协议进程；`runner.native_protocol` 为实际直调工具，不冒充 Agent 模型选择。原持久 Journal 每条工具/summary/issue 记录被有界投影为 `native.journal.*` 观测，保留原身份、序号和原行 SHA，不根据最终 PASS 生成虚假工具事件。故意缺回执的 open 调用没有伪造 tool.end；统一工具闭环检查的是本地协议进程已实际执行并退出。16 条负例观察在本文件对应测试的字面量 POLICY 中按注入点、原计数、code/phase 精确声明，其他错误不豁免；失败 issue 的原 script_command_failed 保留。

资源边界：每次进程总墙钟 10 秒、CPU 5 秒、FD 128、单文件 128 KiB、Journal 64 KiB、输入事件/提示各 32 KiB；外层 12 场景预算 150 秒、输出 1 MiB。子进程组由现有 capture 超时回收。只传 PATH/LANG/TMPDIR，隔离 HOME；原生入口继续使用其本地占位凭据。bootstrap 和事件子进程的审计 hook 拒绝 socket 操作，测试不继承生产密钥。

执行入口：

```sh
PYTHONPATH=.:tests .venv/bin/python tests/check_claude_native_receipts.py ClaudeNativeReceipts.test_real_claude_native_receipt_matrix
```

实际登记 ID `RM-CLAUDE-NATIVE-RECEIPTS-001`，selector `test_real_claude_native_receipt_matrix`，suite_command 为上述文件，suite_args 为 `["ClaudeNativeReceipts"]`；`fidelity=real_dependency_with_fault_injection`、`agent_required=false`，必须附“受控原生 JSON 事件，不是云 CLI 验收”的边界。主线程登记，本次不改 manifest 或生成器。

独立外层 run_unit 验证业务与过程通过，24 条真实进程调用 start/end、16 条精确故障观察，0 待核查。最终私有报告位于 `.data/source-migration/claude-native-protocol-validation/permissions-final/runner.json`。首轮 fixture 的中间目录被 Python 默认建为 0755，RawEvidence 在任何原生执行前正确拒绝；改为显式 0700 后通过，初轮报告保留。测试自身临时设置 umask 077，并以 unittest cleanup 恢复；包括子进程创建的所有证据文件均核验 0600，目录及受控可执行文件 0700，不依赖调用者 shell。Python 编译与规范检查通过。产品修复及已有单测由主线程负责，本 Case 只补本地真实子进程协议证据。
