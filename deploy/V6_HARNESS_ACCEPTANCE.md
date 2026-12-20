# V6 三种 Harness 的真实视频剪辑过程验收

三种真实云剪辑已执行，全部成片通过48帧、尺寸、顺序、叠加与基本音频检查；DeepSeek 1次、Codex 3次真实脚本断言失败，原Case均failed。Claude脚本问题为零，原过程因另一参考搜索的4条错误为needs_review；[独立归属重审](V6_RECORDED_LOG_OWNERSHIP.md)准确核对两份原快照与原SQL身份后，新过程passed，原报告不改。全部沙箱已retired，自有账号已归档并受理会话删除。该结果不是三种Harness全部通过。后文保留原采集设计、本地测试及执行方法，原失败不重放。

## 已实现的采集边界

`tests/run_real_upload_edit.py` 在创建账号／会话之前启动 `tests/real_edit_acceptance.py` 的 `FileLogCapture`。必须给出 API、DSH、媒体、gateway 四类真实日志；不可读、缺角色在任务受理前失败，不浪费一次已知无法审计的云执行。当前同类多实例通过 `service_runner.py` 写同一个角色文件，因此实际四个文件为 `.data/logs/api.log`、`dsh-worker.log`、`media-worker.log`、`model-gateway.log`。如部署使用独立文件，必须显式列出全部实例；不得只取一个实例充当集群日志。发布人员核对 systemd 实例清单与角色日志配置。

采集只读启动后追加的原始字节，记录 inode、device、起止偏移、字节数和 SHA256；文件轮转、截断、链接、读取失败、超限均保留为 `needs_review`。最多 24 个服务日志、合计 4 MiB、4096 个标准化观察、单行 128 KiB；声明最多 512 个真实调用，声明 JSON 超过 96 KiB 时不放行。日志中的代码、提示词和正文不会复制到公开报告，私有目录保留白名单观察和原行摘要。

新增 `sql_snapshot` 在原对话归档前执行一次一致只读事务，六条有界查询，无 JOIN、OFFSET、循环逐任务 SQL：

| 权威 | 范围／返回上限 | 实测索引 |
| --- | --- | --- |
| turns | 原 conversation，16 行加溢出哨兵 | `uk_turn_dedupe` |
| media_jobs | 原 conversation，8 行加哨兵 | `uk_media_dedupe` |
| sandbox_agent_jobs | 上述至多 8 个 job 的 IN 查询 | `uk_sandbox_agent_job` |
| model_gateway_requests | 上述 job，256 行加哨兵 | `ix_gateway_job_state` |
| sandbox_allocation_attempts | 上述 job，40 行加哨兵 | `uk_allocation_attempt` |
| provider_attempts | 原 conversation，仅探测 1 行 | `ix_provider_conversation` |

实际隔离 EXPLAIN 六条为 ref/const、估算 1 行；前两条和部分 IN 查询存在限定身份内 filesort。这是两个隔离会话的计划，不冒充生产大规模成本测量。运行仍使用现有 DB 连接／读超时；事务仅执行六条 SELECT，日志与对象文件 I/O 全在事务外。读取只用于审计，不修改旧授权、原付费任务、workspace 或历史 Take。

所有记录按真实 conversation → turn → job → execution/revision → model_request 关系核验。只匹配一个 ID、但另一个 ID 冲突的记录不被接纳。gateway 当前日志只含 job/model_request 时，使用原 SQL 绑定核查，不往原日志补造 conversation_id。每个原 turn/job 需要生命周期，每个模型请求需要对应 gateway 原观察；本对话之外的无归属错误也不会静默忽略。

## 工具证据与失败口径

旧 `Journal.activity` 的 current/recent、operations 和 SQL `last_issue=0` 不能证明完整工具路径。V6 runtime 使用独立、不折叠的 `tool.start`／`tool.end`；宿主仅在原租约、连续 cursor、execution/revision 校验的事务提交后投影日志，无每次工具调用新 SQL。详见 runtime 实现与 `tests/test_v6_sandbox_tool_events.py`、`tests/check_v6_sandbox_tool_events.py`。

- DSH：读取真实 MCP call_id、operation、started/completed/failed/unknown，保留同一 call 的内部工具事件引用；不由最终文本推断“使用了专用工具”。
- 沙箱：真实工具开始与终结必须闭合，operation、原身份、call_id 一致。工具 ID 显式包含真实 execution，再包含 Harness invocation／MCP session 和原 ID，原 native_call_id 仍留在原日志。
- 跨媒体 Worker 回收不比较不同文件的行号；使用原 journal `sequence` 严格递增，且不超过 SQL `event_cursor`。缺失／非法 sequence、旧 revision、重复终结都不放行。
- 每个 execution 必须有唯一 `sandbox.tool_summary`，原 started/completed/failed/unknown/open/dropped 数量与实际观察一致，summary 顺序必须在所有终结后。缺 summary、掉事件或未闭合为待核查；实际失败、unknown 工具结果、脚本错误、错误日志会阻断。
- 导演允许本 Case 所需的资产／文件／状态读取、`video_read`、`run_sandbox_task` 等明确工具。新的未知路由保留待核查，不扩充白名单绕过。自定义文件剪辑属于本 Case 明确授权；这里核验真实工具选择，不声称从工具名证明任意生成代码的所有语义。
- 核对原任务唯一性、每个 execution 的唯一沙箱分配且已 retired、无额外付费生成、原 gateway 请求已完成。允许不同模型请求合法推进同一原任务，不把请求数大于 1 当重复扣费。

`POLICY` 为 schema 1、`agent_required=true`、阶段 execution/verification、无预期错误豁免。只读本地测试注入的错误不能用于给云任务忽略失败。未知或缺失证据不得宣称通过，不自动再次发起原任务。

原有 ZIP 全字节、RGBA 每个像素、视频全部 48 帧／边界／音频等业务检查保持不变。原清理分支保留：未终态／cleanup 未完成时保留原任务；终态时请求原会话删除并归档自有测试账号。新增字段 `business_passed` 与最终 `passed` 分开；最终 passed 还要求过程 gate 通过和清理请求成功。清理失败、过程失败或待核查均非零退出。

## 外层 runner 的独立复核

内部存储 `<output>.process/{sql-receipts.json,collection.json,claim.json,review.json,assertions.ndjson}`；目录必须新建，不覆盖上次证据。case.assertion 是根据本次真实日志与 SQL 检查结果执行的数值断言，只在全部检查完成时写 passed；同一原 JSON 行同步输出 stdout。

向外层提交的 claim 仅将 `audit_assertions` 源引用映射到外层实际捕获的 `process_output`。所有原行 SHA、身份、调用和错误保持原样；服务日志顺序必须完全相同。外层 `run_real_machine_cases.run_unit` 自己在启动子进程前开启 FileLogCapture，并 independently evaluate_collected；不能因父报告 passed 跳过这一步。内部 SQL snapshot／断言行并不是单独的模型调用证据。

`test_outer_collector_rereads_actual_service_bytes_and_stdout_assertions` 用两套独立文件描述符读取实际追加字节，证明所有行 SHA／身份相等、四个服务字节摘要一致，移除外层 stdout 源后明确 `needs_review`。共享日志的无归属错误保留待核查；不能用 case label 隐藏其他错误。

## 部署后仅执行三个现有 Case

由发布负责人确认 V6 已提交、推送、部署，核对三种 Harness 的云配置和运行包后执行。以下命令是发布后操作说明，本文编写时没有执行。它选择 `RM-VIDEO-EDIT-001/002/003`，每个 Harness 一次，不包括重复 clean-script Case；给三个原 Case 增加零脚本问题门槛，并为本次创建独立私有 manifest／输出目录。外层与子脚本使用相同角色日志顺序。

```bash
cd /data/wujing02/updream-video-agent-ds
service=acceptance
source shared/configure.sh
export PYTHONPATH=.:tests:dsh-worker
export XIAOBAI_RUN_REAL_UPLOAD_EDIT=1
.venv/bin/python - <<'PY'
import copy, json, os, subprocess, sys, uuid
from pathlib import Path
from tests.real_edit_acceptance import POLICY
root = Path(os.environ['XIAOBAI_DATA'])
output = root / 'real-machine-results' / ('v6-harness-' + uuid.uuid4().hex)
output.mkdir(mode=0o700, parents=True)
logs = [('api',root/'logs/api.log'), ('dsh',root/'logs/dsh-worker.log'),
        ('media',root/'logs/media-worker.log'), ('gateway',root/'logs/model-gateway.log')]
source = json.loads(Path('tests/real_machine_cases.json').read_text())
ids = {'RM-VIDEO-EDIT-001','RM-VIDEO-EDIT-002','RM-VIDEO-EDIT-003'}
cases = [copy.deepcopy(row) for row in source['cases'] if row['id'] in ids]
assert len(cases) == 3 and {row['id'] for row in cases} == ids
for row in cases:
    args = row['suite_args']
    args[args.index('--output')+1] = str(output/(row['selector']+'.json'))
    args += ['--require-clean-script']
    for role,path in logs: args += ['--process-log',role+'='+str(path)]
    row['acceptance_policy'] = POLICY
manifest = output/'manifest.json'
manifest.write_text(json.dumps({**source,'cases':cases},ensure_ascii=False,indent=2)+'\n')
argv = [sys.executable,'scripts/run_real_machine_cases.py','--manifest',str(manifest),
        '--case-concurrency','1','--suite-timeout-seconds','1000',
        '--output',str(output/'runner.json')]
for _,path in logs: argv += ['--process-log',str(path)]
subprocess.run(argv,check=True,timeout=3100)
print(output)
PY
```

执行后同时检查 runner 每个 Case 的业务结果、`acceptance.status` 与 `release_ready`，再检查三个原任务的归档／沙箱回收。不可仅检查进程退出码。遇到故障保留同一目录和原任务 ID，由发布负责人判断原任务对账；本工具不重提。

## 本轮实际验证

私有日志 `.data/source-migration/real-edit-process-tests.log`：26 项新采集合同／SQL测试和 1 项已有下载鉴权回归，共 **27 项通过，3.333 秒**。包括真实本地 MCP 子进程执行 → 原 Journal → 真实隔离 MySQL lease/cursor 提交 → 宿主 telemetry → 本采集器；其 API、DSH、gateway 生命周期使用明确的本地受控夹具，**不算三种云 Harness 端到端通过**。另覆盖双 collector、跨 Worker 顺序、错归属、旧 revision、缺源、缺 summary、重复／unknown／超限／轮转／支付任务禁止和原二进制下载边界。

本变更只增加验收期有界读取，不改变业务入口配额、调度、事务或配置；不重复十万用户压测。宿主新增工具日志的运行期成本与边界由 runtime 专项测试记录，不能用本地 fixture 替代最终三次实际云剪辑验收。


两项 `EditProcessSQL` 另用统一 `DirectToolEvidence` 接入，外层真实 `run_unit` 独立执行与采集，`.data/source-migration/real-edit-isolated-process-gate.json` 为 **2/2 passed、release_ready=true**，原工具事件分别 4 与 2 条，错误观察均为 0。host `execute_python` 的真实终结日志提供 `result_category=sandbox_tool_result` 与原 exit_code／sequence；hook 引用原事件和原调用 ID，没有重新制造终结或把本地 MCP 直调称作自主 Agent。

这两个目录 Case 的 `suite_command` 为 `tests/test_real_edit_acceptance.py`，共享 `suite_args=["EditProcessSQL"]`；selectors 为 `EditProcessSQL.test_actual_mcp_journal_committed_sql_and_host_evidence` 与 `EditProcessSQL.test_exact_read_queries_explain_and_foreign_conversation_isolation`。其专属 policy 为 schema 1、agent_required=false、log_phases=[execution]、expected_errors=[]。其他 24 个采集合同测试保持普通单元测试，不全部登记为真机 Case；27 的总数另含一个既有真实 loopback 下载鉴权回归。

## 新一轮针对性复验前的修复

已合入另一窗口 `cc9dda5` 的原始 stdout 和连续轮转保全，统一 runner 默认保存私有证据；记录预算现为 16384，原 4096 的失败报告仍保持原结论。新合成视频通过三段不同频率核验裁切／拼接音频，完整检查音频时长、顺序和静音，详见[新音频夹具](V6_EDIT_AUDIO_FIXTURE.md)。下载成片先按原完成事件绑定、保存原字节和 SHA，再做内容断言；保存失败保留原会话，详见[原始产物保全](V6_ORIGINAL_ACCEPTANCE_EVIDENCE.md)。新三种云 Harness 结果待本批部署后逐一记录，不用本地 FFmpeg 通过替代。

## 二进制附件检查

online-claude1 中的 xxd 调用报 script_command_missing。原有命令清单只列部分文件工具，
未覆盖十六进制查看命令。edit-worker/remote_worker.py 增加 xxd、hexdump、od 的
shutil.which 探测，沿用现有时限和输出上限。不执行候选文件、不安装软件。
sandbox-runtime/runner.py 在三种真实 Harness 共用的 POLICY 中优先提示 Python
有界读取、整文件分块验证和确认外部命令是否存在。提示无法保证模型永远遵守，
执行问题仍以原始记录为准。每次修订继续使用当前实例的真实清单。未改队列、SQL、
命令权限、运行镜像、模型网关或自动重试。已有执行仅按原 revision 观察和回收。

本地用例首次验证因夹具换行转义失败，修正后 49 项业务回归通过。覆盖临时 PATH、
可执行文件发现后移除、探测不执行文件、三种 Harness 实际提示注入、脚本问题分类和
工具事件。仅 Media Worker 需刷新下发代码。部署前备份并检查在途沙箱、任务和租约，
回退原文件不重建已受理的沙箱。真实剪辑验收继续核对全部输入字节、像素与错误记录。

### 生成和验证顺序

734ec45 上的 online-claude2 没有再执行缺失的命令。沙箱脚本在 ZIP 存在之前进入了验证，
首次断言失败。原执行自行恢复并通过原始字节和完整像素验证，过程仍失败。
三种 Harness 共用的指令要求先生成并关闭交付文件，再对同一路径回读。
真实生成和校验错误仍保留，不改变模型权限、工具、付费流程或确认规则。
只影响下一次下发的运行时。
