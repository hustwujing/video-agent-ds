# 已执行任务的共享日志独立归属复核

不同真机用例在同一媒体服务日志中并行出现时，服务原行通常没有测试 `case` 标签。原采集器遇到不能确定归属的错误仍记 `unattributed_process_errors`；不能只按会话不同、时间相近或自称其他 case 忽略。真实参考视频任务的四条失败日志曾落入 Claude 剪辑的采集窗口，Claude 自身没有错误但过程结果为 `needs_review`。原参考视频失败、Claude 原报告及全部观察行均保留。

[独立重审工具](../scripts/review_recorded_ownership.py)只读取已有文件，不访问数据库、服务或模型，不启动、恢复或重放原业务。它不扩展正常 runner 的归属授权，case 的 JSON 自报无法提供有效豁免。

重审需同时具备原目标和另一个用例的 `collection.json`、`claim.json`、`review.json`、`sql-receipts.json`、`assertions.ndjson`，以及原服务日志文件。原 review 对 collection／claim 的摘要必须一致；原 SQL 快照的会话必须与 claim 一致。每个服务源必须完整，准确路径摘要、device／inode、起止偏移、长度与整段 SHA 均须吻合。工具重新采集全部原字节，要求来源元数据、观察投影和缺口与原快照逐项相同。文件已经轮转替换、丢失或投影规则变化时拒绝，不扫描日志猜测原位置。

只有以下证据全满足，宿主才生成内存中的准确 foreign registry：

- 同一原行在两个独立采集内具有相同 SHA、事件、数据、全部投影身份和实际绝对字节偏移；相同文本出现在另一个偏移不算同一事件。
- 原行的 conversation、job、turn、trace 四项身份均完整且相等；另一份 SQL 快照有唯一准确 job，原会话与 turn 一致且已终态。目标自身 job／turn／trace 身份不得被归到其他用例。
- 外部快照会话与目标不同，所有外部快照互不重复；同一错误不能有多个候选归属。

registry 绑定完整目标 collection／claim 摘要和每条观察内容，不能从 JSON 反序列化，也不能移用到已修改快照。evaluator 保留所有 observations，仅对验证成功的准确外部行记录“归属另一个用例”，不会把错误改成 expected 或成功。目标自身错误、第五条未知错误、无身份错误、缺少外部证据或歧义仍保持失败／待核查。原目标的其他专项审查原因与原失败状态不能由归属复核抹除；使用原 manifest 中的 policy，须与原目标 review 的 policy 一致。

资源上限为一个目标、最多四个外部快照、每快照最多 32 个来源／8192 条观察／64 个 SQL job，每文件或源区间最多 4 MiB，总读取最多 32 MiB。读取使用普通文件／禁止末级符号链接，快照读取前后核对 inode、大小与时间；活跃日志仅允许追加，原范围摘要仍必须完全相等。输出只能创建新的私有文件，使用 `O_EXCL` 和 `0600`，不覆盖任何原报告。

```sh
PYTHONPATH=. .venv/bin/python -m scripts.review_recorded_ownership \
  --target "$TARGET_PROCESS_DIRECTORY" \
  --foreign "$FOREIGN_PROCESS_DIRECTORY" \
  --case "$ORIGINAL_MANIFEST" --selector real_video_edit_claude \
  --log "service_log_0=$LIVE/.data/logs/api.log" \
  --log "service_log_1=$LIVE/.data/logs/dsh-worker.log" \
  --log "service_log_2=$LIVE/.data/logs/media-worker.log" \
  --log "service_log_3=$LIVE/.data/logs/model-gateway.log" \
  --output "$NEW_PRIVATE_REVIEW"
```

来源编号必须与原 collection 完全一致，不能交换角色。输出记录原文件 SHA、原状态、逐行归属证据、当前 verifier／evaluator 源码摘要、原 policy／manifest 摘要和新的独立过程判断。`business_execution_verified=false` 表示没有新执行业务；原成片质量仍以原业务验收为准。

[针对性本地文件测试](../tests/test_recorded_ownership.py)覆盖完整双采集回放、原报告不变、SHA／offset／四身份漂移、源缺口、SQL job 错配或缺失、自称 case、假 registry、重复归属、自身错误、第五条未知错误、换 inode／符号链接、字节上限、CLI 独立执行与禁止覆盖。原采集器合同一并回归。首次 CLI 测试发现 `python -m` 产生第二模块类型身份，已将入口委托给规范模块，原失败日志保留；没有放宽 token 类型检查。

实际只读重审原 Claude／参考视频快照时，总读取 1,102,676 字节，四条错误准确归属失败的参考视频任务；新的 Claude 过程判断为 `passed`，自身错误为零、工具事件 26。原 Claude `needs_review`、参考视频 `failed` 保留。私有证据位于 `.data/source-migration/v6-claude-reference-attribution/`，不提交原日志或用户数据。该复核没有重跑云任务、没有在线 SQL，也不作为并发容量或新业务成功证明。
