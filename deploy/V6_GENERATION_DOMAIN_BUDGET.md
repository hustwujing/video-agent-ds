# 真实生成域入口累计预算

`tests/run_real_generation_domains.py` 现在要求每次新调用显式提供 `--max-credits`，取值为 1 到 100000 的整数。缺失、零、负数、小数、布尔文本及越界值在构造 fixture、SQL 或远端操作之前拒绝。100000 只是测试入口的输入上限，不代表允许默认使用该额度。

此改动仅影响测试入口，不增加产品配置、数据库查询或服务。原十个 selector 和业务断言保留，manifest 由主线程统一维护。新增的 13 项普通组件测试不冒充真机 Case，也不增加真机登记数量。

## 图生视频阶段的设计确认

`image_then_video` 只在原生图已完成、已解码并持久化验收结果后，按当前人工导演租约接收一条指向原图的文字确认。小白正常的消息入口依据素材编号确认设计版本。测试账号、租约、工作区摘要、原作业、目标、交付对象摘要与待审版本必须全相符。确认意图先写私有日志，提交后记录消息和内容摘要，原夹具通过收件箱读取并确认处理；父轮次结束时同事务结束该条追加输入。未完成或身份冲突均留待对账，不重发，不清理非终态输入。只有确认成功才能申请独立视频报价。此验证不涵盖浏览器点击、模型审美判断或真实导演接续。

验收使用定向的主键与唯一键读取账号、会话及原图，用 `idx_design_review_run` 和目标键读取单张图版本，收件箱使用 `ix_turn_inbox` 校验唯一父轮和追加输入，最多取两条。复用正常队列准入、提交后通知和追加输入完成协议，不改变存储结构、Redis 配置或服务容量。单次测试最多追加一条自有消息，新增入口调用不并行。

## 提交顺序与恢复

每个 image、video 或 repair 阶段使用同一份 report 中的累计余额：

1. 在获得本阶段 pending approval 前，先持久化 `credit_budget.blocked=true`。此前阶段未核实或没有余额时，不再创建后续 approval。
2. 通过原 `Tools.approval` 取得当前真实报价，保存原 approval ID、目标和完整报价。pending 卡不是批准，也不会触发生成。
3. 报价必须是正整数、属于准确 domain 且不大于剩余额度；否则拒绝，尚未执行 approved 更新或 submit。
4. 将本次 `reserved_credits`、累计已预留及剩余额度写入原 journal，文件 fsync、原子替换及目录 fsync 完成后才进入原批准事务与提交路径。
5. 只有原 job 完成、原供应商回执和原产物验证成功，且该结果已持久化，才解除下一阶段阻断。预留额度始终保留，不因完成、失败、取消、unknown 或局部产物而自动返还。

例如总预算 10，第一阶段报价 3 并完成后只剩 7；第二阶段报价 8 将在批准前拒绝。总预算 10，第一阶段报价 6、repair 报价 4 可以执行；不能让 repair 重新使用总额 10。

任何写失败、未知提交或未核实产物都会停止后续阶段。若最后一次写盘失败，内存中的阻断也保留；调用者不能捕获异常后继续花费。诊断保存再次失败时保留原异常，不用写盘异常替换原故障。journal 为 0600，初建和替换都同步目录；原输出路径存在即拒绝新构造，不提供恢复后重新提交的入口。

原 approval、job、provider 和产物身份保留供只读对账。若提交已发生而 job ID 尚未写入 journal，只能按原 approval 查询权威任务，禁止另建 invocation 重试。预算按实际确认工具的报价计量，不是供应商账单核验或费用退款证明。原准入拒绝的受控等待仍使用同一 approval 和参数；没有新增 unknown 重试。

## 单用例执行参数

提交、部署并核对源码后，在已加载正确线上服务配置的目录执行。下列命令是总报价预算 1000 的单个 `image_then_video` 示例，不是本次已执行记录；输出目录必须新建在数据盘，外层使用统一 runner 保存完整 stdout 与服务日志：

```bash
XIAOBAI_RUN_PAID_MATERIAL_SHOOT=1 XIAOBAI_REAL_PROVIDER_TIMEOUT=2400 \
PYTHONPATH=.:tests:dsh-worker:edit-worker \
.venv/bin/python tests/run_real_generation_domains.py \
  --case image_then_video --max-credits 1000 \
  --output "$XIAOBAI_DATA/real-machine-results/<新独占目录>/image-then-video.json"
```

其余有效 `--case` 为 `image`、`video`、`image_repair`、`video_repair`、`duration_audio`、`image_parallel_chain`、`native_bgm`、`native_subtitles`、`retimed_video`。每次只运行一个明确 case，总额度覆盖它的全部阶段和目标，不能用删除阶段降低验收范围。外层原 manifest args 缺预算时现在会明确拒绝，调度器须记录实际传入的批准上限，不能自动补无限额或默认额度。

该入口仍不证明导演模型路由与声音语义，也没有因此补齐原真机的全部过程 hooks。真实执行后，业务和过程结果仍须分别判定，缺证保留 `needs_review`。本次没有供应商、SQL 或云可用性验证，不提前开放全局付费门控。

`run_real_v6_video_acceptance.py` 的原身份观察／接续入口没有修改；它继承的构造方式及单次 `generate(max_credits=...)` 保持可用。原 45 秒成片只复核原身份和证据，禁止再次 start。

## 本次验证

创建测试账号前，先把原 uid/cid/tid/lease/username 写入私有 journal 并 fsync，再传给现有 `create_case`。提交结果未知或落盘失败时禁止再次 start；原身份供独立对账使用，不增加 SQL 或改变事务。新增两项离线故障检查覆盖提交结果未知和意图落盘失败。

```bash
PYTHONPATH=.:tests:dsh-worker .venv/bin/python -m unittest \
  tests.test_generation_domain_budget \
  tests.test_v6_real_video_acceptance.VideoAcceptanceContract.test_exact_child_target_and_quote_ceiling_stop_before_approval_consumption \
  tests.test_v6_video_report_status -v
```

17 项通过：新增 13 项预算／真实本地 journal 组件检查，以及原继承入口 4 项兼容检查。覆盖累计上限、exact-total repair、未知提交、失败 job、已完成但产物不符、批准前写失败、实际文件 fsync 故障、最终持久化失败、原输出拒绝覆盖和 CLI 多阶段余额传递。SQL、CLI、供应商和存储边界使用受控替身，没有连接数据库或发出网络调用。私有原测试日志保存在 `.data/source-migration/v6-generation-domain-budget/offline-tests.log`。
