# 真机 Case 私有报告身份

2026-12-16 全量准备发现两个入口会覆盖既有结果。本次只调整测试报告路径，不运行付费 Case、不改业务状态、清理规则、原 selector、manifest 或统一过程门槛。

`tests/test_v6_local_asr.py::ChineseLocalAsr` 原来反复写入 `asr-chinese-samples/<name>-process-result.json`。现在每次推理先创建独立的 `asr-chinese-results/<name>-<random>/`（0700），将本次结果排他写入 `process-result.json`（0600），上限 8 MiB。DirectToolEvidence 的 execution_id 使用本次独立目录身份；原输入 SHA256 校验、两条 selector 及 16 项既有断言保留。新增安全元信息仅包含本次路径、执行 ID、输入/结果 SHA 和字节数，不向 stdout 打印转写正文；原 `quality_status=needs_review` 继续保留，不把覆盖短语算人工质量通过。

`tests/run_real_v3_stage_matrix.py` 默认在 DATA 下创建新的 `real-machine-results/v3-stage-matrix-<random>/report.json`。也可传 `--output <DATA内的私有目录>/report.json`；必须是当前用户拥有的 0700 目录，文件使用排他创建和 0600 权限。已有文件、DATA 外路径及软链接在任何 fixture、SQL 或外部工作前拒绝，不自动另起付费尝试。启动时打印本次报告路径，报告上限 256 KiB；原十阶段成功判定、异常和 cleanup 顺序不变。中断或 cleanup 失败不能凭空得到成功报告，可能留下空的已预留文件，原 stdout 仍由外层独立保全。

调用者核查：manifest 的十个 adapter selector 共享阶段矩阵入口且没有固定输出参数；中文 ASR 仅注册 `ChineseLocalAsr` 两条方法。没有运行代码读取被替换的两个固定报告路径。`deploy/V6_ASR.md` 中旧路径是历史实测记录，不重写其含义或原字节。另一个未登记到中文集合的 `RealLocalAsr` 英文专用历史报告不在本轮范围。

没有新增子进程或重试。原 ASR 总期限、内存、段数和输出预算继续由 `shared/local_asr.py` 执行；原阶段 CLI 的 timeout/check/CLI_MAX_OUTPUT_BYTES、任务等待期限及统一 runner 的原日志上限继续生效。本次不是新的云可用性或容量认证。

阶段汇总还要求业务无异常且准确自有会话 cleanup_complete；不能仅凭已收集十项结果就写 passed。原异常继续抛出，清理未完成不得冒称成功。

最小验证使用自有临时目录，实际核对两次默认输出不同、0700/0600、已有文件不变、DATA 外/软链接拒绝；AST 核对原中文 selector 和全部断言保留。两个原中文结果只读计算 SHA，未覆盖。`--help` 和 Python 编译检查通过。私有证据：`.data/source-migration/v6-case-output-identity/validation.json`。未启动 ASR 推理、SQL 或云服务；没有增加镜像实现的测试套件。
