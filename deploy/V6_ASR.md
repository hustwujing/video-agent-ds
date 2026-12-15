# V6 Linux 离线语音识别

本变更把 `core.video_read.transcribe_audio_local` 从 Apple MLX 换为 Linux CPU/int8 faster-whisper large-v3-turbo，保留原函数签名和时间戳、越界、重复幻觉清洗。模型不降级；运行时不下载、不发送模型网络请求、不访问 SQL。`video_read` 与 `reference_analyze` 使用同一实现，错误保留 `code/phase/retryable/side_effect_state`，报告的 `asr_error` 区分“识别失败”与“确实没有语音”。不得把缺包、缺模型、超时当作无声或台词通过。

## 固定依赖与部署输入

- 运行解释器固定为 `DATA/bin/asr/bin/python`，系统 Python 3.12、Linux x86_64。独立 venv；不修改服务 `.venv`，不使用 Landlock 之外的个人 Miniforge。
- `deploy/asr-runtime.requirements.txt` 固定 23 个直接/传递依赖版本及 cp312 wheel SHA256；faster-whisper 1.2.1、CTranslate2 4.9.3、PyAV 16.0.1。测试发现 PyAV 19.1.0 已移除本版本解码调用的 `metadata_errors` 参数，不能无锁升级。
- 模型路径固定 `DATA/models/asr-whisper-large-v3-turbo`，只授予该目录只读权限，拒绝模型根 symlink，不开放 `DATA/models` 或其他模型。安装校验所有五个文件的字节数、SHA256。
- 模型仓库 `dropbox-dash/faster-whisper-large-v3-turbo`（上游推荐的 `mobiuslabsgmbh` 仓库迁移后的名称；这是 OpenAI 模型的 CTranslate2 转换仓库，非 OpenAI 官方账号）。固定 revision `0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf`，完整锁见 `deploy/asr-model.lock.json`。
- 上游依据：[faster-whisper 模型映射](https://github.com/SYSTRAN/faster-whisper/blob/master/faster_whisper/utils.py)、[固定提交](https://huggingface.co/dropbox-dash/faster-whisper-large-v3-turbo/commit/0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf)。`model.bin` 为 1,617,884,929 bytes，SHA256 `e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da`。

本次依赖下载来源是 `https://pypi.tuna.tsinghua.edu.cn/simple`；模型来自 `https://hf-mirror.com` 的上述固定 revision，模型大文件 hash 与上游 LFS hash 交叉核验，小文件 Git blob 与固定提交 metadata 核验后生成 SHA256。镜像仅用于部署前准备；运行时 `HF_HUB_OFFLINE=1`、`TRANSFORMERS_OFFLINE=1`、`local_files_only=True`。安装也仅从已备妥 wheelhouse 读取，pip 使用 `--no-index --require-hashes --only-binary=:all:`。

维护窗口内停写/排空任务、保留旧运行目录和模型包之后执行；脚本不替代总发布流程：

```bash
.venv/bin/python scripts/install_local_asr.py \
  --data-root /absolute/deployment/data \
  --wheelhouse /absolute/private/asr-wheels312 \
  --model-source /absolute/private/asr-model
```

脚本先校验输入，再安装独立 runtime、pip check、导入校验，模型暂存后原子改名，写 `bin/asr/install-receipt.json`。现存模型必须完全符合锁；失败退出，不覆盖不匹配模型。pip 安装不能视作在线原子升级，执行中不启动业务；失败保持停服并恢复备份 runtime，修复输入后重新验证。数据、音频、日志、wheel、模型均保留私有 `.data`，不入 Git。

## 准入、资源与取消

实际调用链为 `edit-worker/main.py → owner_exec → CLI read_video/reference_analyze → transcribe_audio_local → shared.local_asr → local_asr_process`。`media_queue.DISCOVERY_KINDS` 仅含 image_search/reference_discover，两者不启动 ASR；参考分析仍属于 editing。每个活跃媒体任务最多一个 ASR 子进程，参考分析的 SearchPool 只提交一项 ASR；不增加任务、执行池、SQL、Redis或模型账本调用。

按本次线上配置 MEDIA_WORKER_COUNT=2、editing admission 集群总额4/poll总额8，`media_slots` 每实例向下均分为2+4线程。保守同时活跃上界为每实例6、全群12个 ASR；即使续办任务重新进入本地分析也包含在此上界。发现队列 admission4/poll2 与全局4并发不增加 ASR 额度。不是按实例编号分配余数。调用链以外的离线脚本必须另行纳入运维容量，不得绕过任务池向在线服务灌入音频。

每子进程 `RLIMIT_AS=8 GiB` 是**地址空间**上限，因原生模型映射/分配，4 GiB 实测 `std::bad_alloc`；不能把约2 GiB 样例 RSS 当作硬上界。上述最大12进程的地址空间上限合计96 GiB（每实例48 GiB）；此外仍有 CLI、FFmpeg、服务本体资源。宿主机本次约1 TB内存、625 GB available是容量快照，不能替代高峰压测。线程默认1、最大4；默认总 native推理线程上界12，调至4时48，OpenBLAS固定1。没有新的无界排队或扇出。

其他统一配置由 `runtime_config` 提供：默认90秒墙钟（接口不再隐含缩成45秒，显式传入剩余期限时取更小值）、最长600秒输入、最大1 MiB结果、2000段；硬限同时覆盖stdout/stderr、结果文件、文件描述符128。临时文件仅进入 `TMPDIR`（媒体工作空间）或 DATA/tmp，结束清理。子进程设置 PDEATHSIG，并核对父PID，父退出立即杀死；本地取消回调由 `process.run` 约0.35秒检查，不做租约SQL查询。线上外层任务继续使用既有租约/取消机制，终止CLI后PDEATH回收 ASR。`Cancelled/LeaseLost` 透传，禁止转换为空转写；恢复时不能凭本地ASR失败重发已受理云模型。

## 恢复矩阵

| 触发 | 行为与恢复 | 日志/产物 |
|---|---|---|
| 模型/解释器缺失 | 返回 asr_unavailable；保留输入；修复固定包后由原任务协议决定恢复 | 规范error、phase、none，无空成功 |
| duration/timeout非有限或越界 | 启动前拒绝；不截尾、不换小模型 | 实际值和配置边界 |
| 解码失败/内存不足/输出超限 | 子进程退出；有界错误；不自动重试或付费兜底 | 错误类、安全原因、字节/段数边界 |
| 墙钟超时 | TERM/KILL整个子进程组并等待回收 | asr_timeout、耗时和限额 |
| 取消/LeaseLost | 杀进程、清理TMP、异常继续向上传播 | 不生成可提交的ASR成功结果 |
| CLI父进程退出 | PDEATHSIG=SIGKILL，含父退出竞态检查 | 原任务租约协议继续对账；无孤儿ASR |
| 重复执行/多实例 | 只消耗原任务执行额度；无外部副作用、无新账本身份 | 原任务完成CAS仍约束结果发布 |
| ASR完成后任务取消 | 外层提交检查拒绝迟到结果；禁止解锁未提交依赖 | 原任务取消状态有效 |
| 安装失败/回滚 | 保持维护停服；保留模型和用户资产；恢复完整旧runtime | 安装receipt/hash；不得宣称健康 |

`asr.completed/asr.failed` 不记录转写内容、原路径或凭证，错误原因通过 safe_reason 截断/脱敏，失败记录耗时、内存/线程/时长/输出/段数界限。错误没有原生异常文字或私有路径泄露到用户输出。

## 验收证据与边界

隔离测试命令（非生产写入）：

```bash
ASR_REAL_TEST=1 PYTHONPATH=.:tests \
XIAOBAI_DATA=$PWD/.data/source-migration \
TMPDIR=$PWD/.data/source-migration/tmp \
.venv/bin/python -m unittest test_v6_local_asr
```

真实模型测试从隔离 `asr-deployment-test` 的固定路径加载，使用本地 espeak-ng 生成6.676秒英语句子；包括实际识别、8 GiB资源约束、超时、取消、512 MiB内存失败、输出限制、父退出和真实Landlock内完整推理。注入 fake native module 的测试单独标记，用于确定性错误、有限值、临时清理、Cancelled/LeaseLost传播、只读边界；不能称为云推理。无付费/云模型调用，未执行十万并发压测、线上发布或线上业务验收。该轮短样例不覆盖中文和长音频；新增证据与局限见下节。

最终14项测试全部通过（9项确定性边界/权限测试、5项真实固定模型测试）。最终Python3.12推理在8 GiB限制下返回完整英语句子，11.65秒、peak RSS 2,113,417,216 bytes；Landlock内完整推理12.68秒。结果记录在私有 `asr-real-result-final.json`，测试过程在 `asr-final-tests.log`，离线安装在 `asr-offline-install.log`。这是本机真实模型证据，不是云模型或生产验收。

参考分析总期限使用 `REFERENCE_ANALYSIS_TIMEOUT_SECONDS`（默认900秒），从原任务 started_at 计时，包含下载、ASR、四段分析；恢复不重置。检索仍为120秒。模型预留原有单行查询取得剩余时间，并经 ContextVar 约束原请求传输timeout；到期不新发请求，不因超时换路由。ASR自身取显式调用者剩余期限与配置90秒较小值；未传期限则使用配置，最外层媒体执行器仍负责整个任务剩余期限和取消，不增加原任务总预算。

## 中文与较长真实音频专项

输入来自既有迁移夹具 `bp_seawater_filter_rewrite/assets/versions/filter_full_reference.mp4`，视频109.900秒。FFmpeg提取16kHz单声道PCM后的完整音频109.876秒；从5.5秒起截取的短音频12.096秒。没有新生成、联网下载或云模型请求。短/长WAV SHA256分别为 `01e7758f37ca01846ebce66710d78a621687f777e9ef62fd4b25a60001eb3e95`、`aa0414f71634f9abd1fcf687aba74f850268f62fb7549d868f067cebab461c3a`。全部实验仍为固定模型、CPU/int8、单推理线程、8GiB地址空间、90秒进程墙钟及原输出限制；没有多模型兜底、参数失败重试或多进程扇出。

配套 `filter_full_dialogue.srt` 明确以ASR句界并参照作者剧本修正专名；不是独立人工标注金标准。以下“文本差异率”为去掉标点/空格、保留汉字/字母/数字后，转写与该既有文本的Levenshtein距离除参考字符数（长512，短84）。它只报告本样本一致性，不是对泛化中文准确率的认证。

| 单次实验 | 耗时秒 | peak RSS bytes | 与既有文本差异 | 实际观察 |
|---|---:|---:|---:|---|
| 原参数短音频 | 13.93 | 2,114,510,848 | 9/84 | 主体对白可识别，斌哥/贾克斯/香槟等专名或词汇有误字 |
| 原参数完整音频 | 52.37 | 2,113,855,488 | 172/512 | 首0–29.98秒出现无关套话，遗漏真实开头；不能算内容通过 |
| 普通VAD，静默500ms | 57.61 | 2,135,814,144 | 47/512 | 恢复开头，漏掉105秒后的尾段，未采用 |
| chunk_length=15 | 90.25（含回收） | 未取得完整结果 | 无 | 原总限内超时，未采用 |
| clip_timestamps每20秒 | 72.88 | 2,113,150,976 | 139/512 | 首窗口仍错误，未采用 |
| 实际音频数组独立20秒段 | 70.21 | 2,114,969,600 | 首窗口仍错 | 每段独立解码且共用模型，但仍有开头幻觉，未采用 |
| 保守VAD threshold=.2 / 静默500ms / pad1000ms | 53.16 | 2,135,494,656 | 38/512 | 恢复开头、主体及尾部“疯狂回家…启动”；尾句仍有错字，首句起点偏早 |

源MLX代码使用 `condition_on_previous_text=False`、no_speech=.6、compression_ratio=2.2、logprob=-1；无独立切块或VAD。Linux实现保留这些解码约束，本轮采用固定包内Silero的保守VAD来减少前置音乐导致的错误窗口；不按“点赞”等关键词删除结果，不填参考字幕、不自动更换模型。Silero数据来自已hash锁定的faster-whisper wheel，无新依赖或运行时下载，只有同一个ASR子进程。并未运行Apple MLX进行模型间质量比较。

质量残余必须保留：首句时间戳可能提前约2.6秒；人名、游戏专名和短促尾句仍不可靠，不能宣称逐字台词/精确口型校验。识别到文字只构成ASR证据，不代表语义事实全部正确。若需求以这些专名、每字内容或精确时间为验收门槛，仍需独立标注/定向复核；不能拿本机进程成功消除此缺口。

初始失败、全部候选参数、原始转写和对照均保留在私有 `asr-chinese-samples/`：`inference.log`、`comparison*.log`、`chinese-*-result.json`、`report-*.json`、`text-comparison.json`，不提交音频/转写正文。测试新增公共入口默认配置/更短期限/超出配置裁剪，以及真实中文首、中、尾语音回归；不会将已有失败结果覆盖成成功。

最终采用参数后的14项专项在127.493秒内通过：10项确定性边界/权限测试，英语真实推理12.53秒，真实Landlock内推理12.84秒，以及公共 `transcribe_audio_local` 未指定语言/超时的中文短、长样本。短样本27.24秒、RSS2,129,469,440 bytes；长样本73.47秒、RSS2,132,484,096 bytes，自动识别为zh、70段，首/中/尾断言通过。未指定语言与显式zh的耗时分别记录，不能拿53.16秒替代实际公共入口73.47秒。两者均受90秒原配置限制；这不保证600秒任意音频都能在90秒完成，超时仍明确失败。

最终日志 `asr-chinese-final-tests.log`；中文结果独立保存为 `chinese-short-final-result.json`、`chinese-long-final-result.json`，原失败记录不变。通用错误、租约、取消、父退出的既有专项证据沿用；本轮没有重复全部故障实验或新增SQL/云调用。编译、规范链接检查和 `git diff --check` 通过。中文质量仍按上述残余保留 `needs_review`，不是以14项断言宣告内容无误。


### 中文样本统一过程验收

两个中文 selector 已接入 `DirectToolEvidence`，按输入 WAV SHA256 绑定独立 execution 身份，记录实际公共 transcribe_audio_local 调用、固定引擎、唯一调用次数和前后输入摘要断言；outer `run_unit` 独立捕获整套件 stdout/stderr，默认 1 MiB、此次 240 秒总期限。旧日志没有 hook，未回填或伪造历史事件；只重新执行两个原授权离线样本，不重跑云端/其他边界。

新结果分别为短片 23.29 秒/RSS 2,133,995,520 字节/8段，长片62.77秒/RSS 2,136,170,496 字节/70段，总套件86.281秒。`v6-chinese-process-report.json` 独立采集两 selector 均 process passed、各2个工具事件、0已观察错误、无截断；逐次结果保存在 `asr-chinese-samples/chinese-*-process-result.json`，没有覆盖旧 `*-final-result.json`。运行位置在隔离测试中注入，模型与推理是真实离线固定版本，故 manifest 建议 fidelity=`real_dependency_with_fault_injection`、agent_required=false，不宣称真实 Agent 选择。

**内容质量继续 needs_review**：phrase coverage 断言只证明指定真实语句和首中尾覆盖，不能证明全字准确、时间戳准确或独立人工金标准。套件额外输出 quality_status=needs_review；注册标题须写“机器边界与过程”，不能把该 passed 升格为整个 ASR 产品质量 passed。旧幻觉/专名/尾句/时间戳误差记录全部保留。
