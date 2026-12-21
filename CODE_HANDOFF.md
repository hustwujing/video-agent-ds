# Video Agent DS 代码交接指南

本文供接手项目的开发者和 Code Agent 使用。所有路径均相对源仓库根目录。交接范围是现有代码及其运行契约。目标环境、迁移范围和依赖选型由接手团队确定。下文出现的组件名仅描述源项目现状。

## 00 交接完成只看两项硬性要求

1. **保留本项目架构，包括并发控制和超高流量保护。** 保持服务职责、数据权威、队列准入、租约与跨实例恢复、幂等和外部副作用边界。接入方式由接手团队决定。
2. **迁移本项目全部测试用例，在目标项目全部运行通过。** 包括清单内的真机 Case 和清单外的原有测试。交付的是能在目标项目复跑的测试及本次实跑结果。只跑受影响子集、沿用源项目报告或仅验证启动均不能交付。

本文其余内容用于帮助落实这两项要求，不指定目标基础设施或开发流程。

### 如何证明用例没有漏迁

- 固定实际移植的源 SHA，以该版本 [真机清单](tests/real_machine_cases.json) 的 cases[].id 为核对依据。按第 02 节动态统计唯一 ID，逐项核对。另盘点 tests/ 下独立测试、检查脚本和其他目录的测试入口，分别对账。
- 连同断言、夹具、测试数据生成器、执行器、过程日志检查和真实工具路径检查一起迁移。允许适配环境与路径，保留原测试意图、覆盖和严格程度。改名时提供源 ID 到目标用例的映射。禁止删例、弱化断言、用模拟成功替代原真机要求。
- 在目标项目最终候选版本运行全量。按源 ID 比对实际结果，重复记录或新增用例不能抵消缺项。失败、跳过、未执行、待核查、缺少过程证据均计为未通过。环境或权限阻塞时记录缺口，补齐后跑完。修复后在最终版本复核全量结果。
- 交付源与目标 SHA、架构对照、用例映射、执行命令、逐条结果与脱敏证据位置。真机验收要求源清单中的每一个 ID 都有对应的通过证据，清单外测试也须全部通过。这里给出的是验收目标，尚未在目标项目执行。

## 01 可直接复制给 Code Agent 的任务

```text
读取 CODE_HANDOFF.md，先按第 02 节获取远端业务分支最新提交并统计用例。先确认本次要移植的能力与目标仓库。
分别阅读两端 AGENTS.md 及相关目录约束，再读源 docs/CODING_STANDARDS.md 和对应分章。
逐项追踪入口、持久状态、执行主体、外部副作用、失败恢复、用户可见结果和测试。
根据实际代码列出已有实现、缺失项和冲突。每项给出文件路径、函数或表名、提交 SHA 和依据。
没有证据的事项标为待确认。保留第 03、04、04A、04B 节的职责边界和行为，严格按第 00 节迁移并运行全部用例，全部通过后才能交付。
```

单独传递本文时，请一并提供源仓库读取权限。源仓库针对原机器的部署授权、路径和推送脚本仅适用于原环境。

## 02 获取业务分支最新提交并选择补丁

唯一指定的来源是 [feat/source-todos-20261219](https://github.com/hustwujing/video-agent-ds/tree/feat/source-todos-20261219)。每次开始交接或增量同步时重新获取远端分支头，记录本次 source_sha。代码、测试、配置和规范都从该提交读取。本文所在分支只用于传递指南，文中相对路径以本次源代码树为准。

在目标仓库执行。拉取失败时停止，避免误用上次的 FETCH_HEAD。以下命令不切换工作区。

```bash
git fetch --no-tags https://github.com/hustwujing/video-agent-ds.git refs/heads/feat/source-todos-20261219 || exit 1
source_sha=$(git rev-parse --verify 'FETCH_HEAD^{commit}') || exit 1
echo "$source_sha"
python3 - "$source_sha" <<'PYTHON' || exit 1
import json, subprocess, sys
manifest = json.loads(subprocess.check_output(
    ["git", "show", sys.argv[1] + ":tests/real_machine_cases.json"]))
ids = [case["id"] for case in manifest["cases"]]
if not ids or not all(ids) or len(set(ids)) != len(ids) or len(ids) != manifest["total_cases"]:
    raise SystemExit("用例清单为空、ID 缺失或重复、或总数不符，请先核对")
print("本次应通过的真机用例数", len(ids))
PYTHON
git status --short
```

交付前再次获取同一远端分支并与本次 source_sha 比较。若有更新，核对新增、修改和删除的内容，按最新提交更新移植清单并重新执行全量验收。

- **有共同历史**。从目标已吸收的最后一个源提交开始。用下列命令核对共同祖先、等价补丁和依赖。已有 squash 或手工移植时还要对照文件、表结构与测试。不要把整段历史盲选进目标。
- **空项目或无共同历史**。优先从固定 SHA 建导入分支，或将该 SHA 的 Git 快照导入目标独立子目录并记录来源。随后才逐条挑增量。单挑分支头只会拿到最后一个补丁。
- **仅迁移部分能力**。从 API 到 Worker、共享协议、DDL、配置、前端、模板、提示词和测试追完整依赖。对照 `git show --stat <sha>` 检查删除和重命名，避免复活旧 Worker。分支新增提交单列审查，未提交文件和 .data/ 均不属于基线。

```bash
# 仅用于共享历史、工作区干净且已确认起点的情况
base_sha=$(git merge-base HEAD "$source_sha") || exit 1
git cherry -v HEAD "$source_sha" "$base_sha"
git log --reverse --topo-order --format='%H %s' "$base_sha".."$source_sha"
git diff --stat "$base_sha" "$source_sha"
# 在目标集成分支按清单逐条执行 git cherry-pick -x <sha>
# 冲突时核对两端协议，再 git cherry-pick --continue 或 --abort
```

## 03 先读懂一条请求

| 执行主体 | 从仓库根目录开始追踪 | 必须保留的行为 |
|---|---|---|
| 静态入口与 API | frontend/、api/main.py、shared/api_gate.py、shared/admission.py | 静态资源独立服务。鉴权前先有界准入，鉴权后校验账号、会话、资源范围。保留 SSE 重连、查询、取消和交付通道 |
| 导演 | dsh-worker/main.py、shared/director_queue.py、shared/director_inbox.py | SQL 领取轮次，恢复会话。已有可用 DS 会话时用户消息走追加路径，不等待当前轮结束，不另开并发导演 |
| 统一 Media Worker | edit-worker/main.py、shared/media_queue.py、shared/media.py | 目录名沿用 edit-worker。图片、视频、编辑、检索分开调度和限额，新任务与续办隔离，清理可独立推进。保留图片依赖与并行规则 |
| 沙箱与模型网关 | sandbox-runtime/、model-gateway/main.py、shared/sandbox_authority.py | 沙箱 Agent 获取环境及工具说明并自行写脚本。网关校验短期权限并结算预算。禁止恢复导演直接提交脚本执行的入口 |
| 素材索引 | material-indexer/main.py、shared/material_indexer.py | 按权威版本构建派生索引，持租约发布，支持多实例接管和重建 |

沿一次提交追踪到 MySQL 任务和事件，再追到领取租约、外部请求身份、结果落库、对象引用、SSE 和用户可见结果。任何实例退出后，另一实例都应能从持久状态续办。禁止依赖粘性路由、本地文件或消息投递次数推断任务完成。experiments/ 中被线上引用的领域代码应保留，不能把 Demo 的单机调度搬回线上。

## 04 按问题定位代码

| 要回答的问题 | 优先阅读 | 改动时要保持的约束 |
|---|---|---|
| 哪份数据可以裁决任务状态 | shared/schema.sql、shared/material_schema.sql、shared/db.py、shared/lease.py | MySQL 保存会话、任务、事件、租约和请求账本。写回校验当前租约与状态，过期执行者不能覆盖接管者。远程调用放在事务外 |
| 消息丢失或重复会怎样 | shared/event_wakeup.py、shared/live_state.py、shared/turn_ready.py、shared/media_ready.py | Redis 唤醒与活动缓存可重建。丢失通知后仍能从持久队列恢复，SSE 按事件游标补读。缓存故障时限制回源并发与次数 |
| 能否重试付费操作 | shared/external_reconciliation.py、shared/provider_capacity.py、shared/sandbox_control.py | 先持久化请求身份。明确拒绝按真实原因展示并释放占用。结果不明时按原身份对账。超期释放名额不代表原请求失败，也不授权重提 |
| 更换实例后文件在哪里 | shared/objects.py、shared/workspace.py、shared/workspace_projection.py | BOSS/S3 存放不可变对象，数据库保存引用。按会话、版本和摘要恢复。保留任意类型上传文件的原始字节，预览失败不能删除原件 |
| 素材是否可见、可用 | shared/materials.py、shared/material_search.py、shared/material_cache.py | MySQL 保存版本和权限依据。Milvus 是派生检索索引，本地 SQLite 只记录缓存。命中结果仍须核对权限与版本，任务绑定的历史版本不能被最新版替换 |
| 容量由谁控制 | shared/runtime_config.py、shared/settings.py、deploy/CONFIGURATION.md、deploy/SERVICE_CONFIGURATION.md | 区分集群配额与本地执行池。同类实例配置一致，按部署数均分的预算向下取整，余量保留。校验总连接数、并发、字节和超时上限 |
| 从哪里查失败原因 | shared/errors.py、shared/error_diagnostics.py、shared/business.py、shared/telemetry.py | 关联任务与原请求，区分提交、查询、解析和交付。保留安全错误码、阶段、状态和可定位原因，禁止输出密钥、签名地址或原始响应正文 |

举例，用户反馈“视频已生成但聊天里看不到”。先核对会话和媒体任务，再按原请求查看供应商终态。随后检查对象是否已保存、引用是否进入当前会话、交付事件是否落库、前端是否按游标消费。记录最先缺失的证据。排查期间不要重新生成视频。

## 04A 并发控制和超高流量保护

按 [容量规范](docs/standards/06-configuration-capacity.md) 和 [入口规范](docs/standards/09-api-frontend.md) 从入口到执行端逐层核对。速率限制每秒能开始多少次，并发限制同时占用多少资源，队列上限限制已受理的等待量。三者分别测试。

| 场景 | 应保留的行为和验证方法 |
|---|---|
| 用户集中提交 | 入口先限制请求和连接，API 鉴权前限流。令牌桶允许有限突发，耗尽后按速率补充。验证短时连发、持续超额、恢复放行。过载时保留草稿和原 request_id，遵守 Retry-After，避免客户端同步重试 |
| 多实例同时抢占 | 多个 API 同时提交同账号、同会话及不同账号请求，检查幂等、账号上限和公平推进。进程池只保护本机，集群额度不能随副本倍增。份额为零时待命，禁止强行提到 1 |
| 慢供应商占满执行池 | 分别打满单类任务，验证其他类别、续办、清理仍能推进。普通请求饱和时应能查询、取消和交付。模拟执行进程退出，检查租约接管、配额归还和迟到回执 |
| 大量重连和缓存失效 | SSE 单独限额、续租和按游标恢复。模拟缓存失效与依赖故障，检查并发回源、超时、退避和恢复后的请求峰值，禁止无限轮询和全表扫描 |
| 大文件与慢客户端 | 对上传、预览、下载分别检查连接、字节、内存、临时文件和超时上限。中断传输后检查资源释放，核对普通会话延迟 |

先追 tests/check_submission_burst.py、tests/check_admission.py、tests/check_overload_client.cjs 和 tests/check_mixed_capacity.py，再阅读 [十万到达测试](tests/run_ultimate_100k.py) 的隔离要求。原脚本使用真实 HTTP、SQL、Redis，浏览器抽样，执行器及供应商受控。报告须区分该压测与真实云端吞吐量。

以十万用户同时到达、分批持续完成为目标。记录实例数、实际预算、混合业务比例、峰值请求率、队列等待、拒绝量、完成量和资源峰值。跟踪约 3 个任务完成交付并清理，再确认下一批等待用户进入执行。仅返回限流响应、十万条静态记录或十万空连接均不能证明通过。出现长期饥饿、重复扣费、配额漂移或资源泄漏时，架构验收未通过。

## 04B 配置项从哪里查

- [数值配置表](deploy/CONFIGURATION.md) 逐项列出默认值、范围、作用域和中文含义，表内省略 XIAOBAI_ 前缀。配置数量以本次源提交中 shared/runtime_config.py 的 GROUPS 各组条目总数为准。用 PYTHONPATH=. python scripts/render_config_reference.py 生成后与原表比较。代码默认值与环境实效值分开核对。
- [服务配置说明](deploy/SERVICE_CONFIGURATION.md) 覆盖地址、模型、凭证来源和加载顺序。另核对 shared/configure.sh 与实际读取点，后加载的同名值覆盖前值。迁移记录只写密钥来源，不填密钥内容。
- 区分部署输入与进程间参数。例如 XIAOBAI_MEDIA_JOB_LEASE 由 shared/business.py 按任务传给子进程，不可配置成所有任务共用的固定值。

以下补充基线服务配置表未逐名列出的素材馆参数。

| 变量 | 未设置时的行为 | 接手时检查 |
|---|---|---|
| XIAOBAI_LIBRARY_ADMIN_USERS | 空名单，按英文逗号分隔账号用户名 | shared/materials.py 的 is_admin 先检查 XIAOBAI_LIBRARY_DEFAULT_ADMIN。其代码默认值为 1，所有已登录用户可查看完整上传记录，改为 0 后才按名单判定。修改操作仍检查归属 |
| XIAOBAI_LIBRARY_BOS_PREFIX | 在原对象前缀后追加 /library | 检查 shared/materials.py 和历史对象引用，迁移后验证历史素材可读 |
| XIAOBAI_LIBRARY_CACHE_ROOT | DATA 下的 material-library 目录 | shared/library_paths.py 要求位于允许的数据路径内。检查本地容量、权限和清空缓存后的重建 |

## 05 移植后的验收与交付

1. **核对差异**。按 [架构](docs/standards/01-architecture.md)、[租约](docs/standards/02-distributed-protocol.md) 和 [代码审查清单](docs/checklists/code-review.md) 核对服务边界。SQL 优先单表索引查询，只取必要字段和行，列表设服务端上限。保留关键查询执行计划。
2. **保全数据**。允许停机、改表和用受控 SQL 转换旧数据。按 [数据库清单](docs/checklists/database-change.md) 备份并在隔离库演练恢复。核对历史模板、账号、会话、任务、素材版本、对象引用和未决请求身份。不得伪造确认、付费授权或完成状态。
3. **验证故障恢复**。在隔离环境模拟两个实例同时领取、租约过期后旧实例迟到写回、进程退出、重复提交、取消与完成竞争、超时后迟到回执。逐项检查只有合法执行者写回、未重复收费、占用只释放一次、取消或删除后无错误发布。使用自有测试数据与可控回执。
4. **验证容量**。目标是十万用户同时到达后分批准入。记录混合流量、资源上限、等待时间和完成率。观察已准入任务能交付和清理、下一批能进入，过载用户保留草稿与查询取消通道。静态数据量不能证明并发能力。
5. **核对测试证据**。从 tests/real_machine_cases.json 查受影响用例，查看 scripts/run_real_machine_cases.py 的参数和环境要求。按 [测试发布规范](docs/standards/12-testing-release.md) 优先跑新增针对性用例，再全量回归。核对实际工具路径、过程日志和产物，证据缺失标为待核查。发布与回退参考 [部署清单](docs/checklists/deployment.md)，回退前核对新写入数据与原外部请求，防止旧进程重复执行。

每项移植能力保留一行记录。未运行的检查写明原因，便于下一位 Agent 从缺口继续。

| 能力 | 源 SHA 与入口 | 目标提交与入口 | 保留的状态与执行主体 | 冲突及处理依据 | 用例、日志与产物 | 未决问题与回退方式 |
|---|---|---|---|---|---|---|
| 待填写 | | | | | | |
