# V6 源模板不可变发布与历史可运行性

本步骤只发布已存在、准确匹配的源模板身份。入口为 [migrate_v6_materials.py](../scripts/migrate_v6_materials.py)，不使用仅适合首次 bootstrap 的 `import_materials.py` 重跑覆盖。源 commit 固定 `80c7105c79b6a9b68cd95278413183d276d0e36d`。代码不增加在线格式兼容，不重绑旧会话，不修改旧包、历史 Take、原 paid ID 或审批。

## 发布范围与当前状态

- 23 套源候选全部通过严格加载与编译校验；43 镜源蓝图默认展开 39 镜，长镜头和报价另见 [模板迁移](V6_TEMPLATES.md)。
- 23 个 slug/entity_id 均准确匹配已有 SQL 身份；22 个活动模板追加不可变版本，1 个已软删除模板 `preserved_archived`，不复活、不追加归档版本。
- 本地准备已经执行，生产 SQL/BOSS 发布尚未执行。私有计划在 `.data/source-migration/v6-material-prepared/plan.json`，SHA256 为 `7fa19c03213c10ffa527420ac76dd7bbdc5ad54f9083675d528fe9f41d9f7868`；原批准基准 release revision 为 **2004**。
- 后续只读角色审计已观察到素材数量增加，说明原核查后生产仍有写者。该计划必须保持 2004 CAS，不能改一行 revision 继续执行。停写后先重新做完整只读映射核查，审阅差异，再重新 prepare；包内容可保持相同，但新计划须重新审核基准。
- 其他素材类型、当前版本、owner/item_key/ctime、所有旧版本、文件明细、精确引用与 usage 保留。旧会话继续原版本，新检索在 Indexer 发布新候选后发现新版本。

## 原有版本的严格协议核查

生产蓝图只读一致快照包含 37 个身份（33 活动、4 软删除）、64 个历史版本；当前或被绑定的精确版本并集为 40，绑定版本为 15。逐包原 BOSS ZIP 使用原 SHA256/size 校验后加载、默认编译；没有用新版源内容替换旧会话依赖。

- 37 个运行相关版本全部严格 load/compile 通过，含三个非当前旧绑定版本。无需为它们补声明或改变引用。
- 另外两个未绑定软删除版本也严格 load/compile 通过，但仍保持归档。
- 一个未绑定软删除旧 V2 包严格拒绝。它的 7 镜缺 `motion_primitive/default_scene_detail/qc_must_keep`；动作描述只能证明动作，不能证明场景与 QC 创作约束，因此不得猜补。只保留历史，不进入 V6 运行迁移。
- `dafeiyu_pet_comedy` 原 V2 素材版本使用准确 `char_dafeiyu` 原角色版本完成 4 镜编译。这里的 V2 是素材版本号，蓝图 schema 为严格 `template.blueprint/v3`。

40 个精确蓝图 ZIP 共 3,015,651,467 字节；读取按包顺序进行，单包 512 MiB、总量 4 GiB、每包 240 秒预算，零 BOSS 写入。原包和逐包报告留在私有 `.data/source-migration/v6-original-blueprint-packages/`、`v6-original-blueprint-runtime-audit.json`；准确大肥鱼角色另有 `v6-dafeiyu-exact-runtime-audit.json`。

角色/小队只读声明核查使用主键游标每页 64 个身份、精确版本键批查、每批 64 个有索引 EXISTS 绑定探测，不下载全角色库。该次快照共 1,942 身份（1,913 活动）、2,385 历史版本；当前或绑定并集 1,944 版本、20 个绑定版本，全部 `template.character/v2`，必需身份/名称/域及列表/视图声明没有缺项。角色 loader 没有蓝图式必填 `files` 契约，不能把无 `files` 误判为缺陷。本核查不等价于全部角色媒体下载或实际编译；只有准确大肥鱼角色补做了原包读取与编译。报告 `v6-character-bound-audit.json` 只存私有目录。

## 准备、维护与发布协议

1. `inspect` 只读：一致快照读全局 release，按 `(kind,slug)` 与 `(kind,entity_id)` 两组最多 23 键读取，包括软删除身份；缺映射或双重命中直接失败，禁止新建重复身份。
2. `prepare` 仅本地：验证全部 23 包转换报告和每个文件的清单摘要，调用严格 loader，再用既有素材打包器校验。统一 ZIP 时间/权限/顺序以获得稳定字节，复制预览，重新核对源未变化，最后原子发布准备目录。单包文件/字节与总计划 JSON 有界，源/输出不能相互包含。
3. `apply` 先验证准备计划与所有对象 hash；进入 `maintenance.offline()`，确认全部写者停止、任务/租约/外部在途已清理、其他 SQL 客户端退出，再验证 2004/实际审定基准，生成完整数据库快照。
4. ZIP/预览上传全部位于 SQL 事务外。每个包单独短事务：固定 `material_release_state` → `material_items` 锁顺序，重检全局 revision 与该素材原整行身份/版本/mtime，调用既有 `publish_item` 和 `record_release`。版本、文件索引、搜索投影、变更、水位及上传历史一起提交。
5. 重入仅接受准备计划的连续已提交前缀：精确 owner/item_key、版本 old+1、包 SHA、严格递增 release 必须一致。无关发布、修改归属、软删除状态变化及缺行均拒绝。已完成包不重复上传、不产生重复版本；准备后但提交前失败允许留下未引用内容寻址对象，不能将其误算为发布成功。
6. 发生中断保持停写，检查原计划前缀后用新的备份/报告路径继续同一计划。若需要回退，使用完整备份恢复至空隔离/受控恢复库并验证后切回；不能仅回退代码或原地重写旧版本。原 BOSS 包和未引用候选都不自动删除。
7. 完成后先启动 Indexer，等待新不可变 collection 候选数量/摘要/样本和 SQL 发布指针通过校验，再恢复业务服务。脚本不直接调用 Milvus、不改 alias、不绕过 leader lease CAS。

## 命令与生产门槛

以下只描述发布负责人停写后应使用的参数，本次没有执行生产 apply。凭证仅从部署私有环境加载，不写命令参数/日志。

```bash
PYTHONPATH=. .venv/bin/python scripts/migrate_v6_materials.py inspect \
  --source .data/source-migration/v6-blueprint-candidates \
  --output .data/source-migration/v6-material-mapping-stopped.json
PYTHONPATH=. .venv/bin/python scripts/migrate_v6_materials.py prepare \
  --source .data/source-migration/v6-blueprint-candidates \
  --mapping .data/source-migration/v6-material-mapping-stopped.json \
  --validation-report .data/source-migration/v6-blueprint-candidates/migration-report.json \
  --output .data/source-migration/v6-material-prepared-stopped
PYTHONPATH=. .venv/bin/python scripts/migrate_v6_materials.py apply \
  --prepared .data/source-migration/v6-material-prepared-stopped \
  --backup-dir .data/source-migration/v6-material-backup-stopped \
  --report .data/source-migration/v6-material-release-stopped.json
```

先审核新 mapping 与原 2004 的差异，再运行 prepare；不能将“命令能跑”当作基准获准变化。运行状态/scope 离线迁移另见 [V6 模板与历史数据](V6_TEMPLATES.md)，分镜修订另见 [V6 分镜修订](V6_STORYBOARD_REVISION.md)。发布本身不重算或授予生成确认。

## SQL、恢复与容量证据

新增查询只有全局唯一 release、两组唯一索引映射、最多 23 个 PK 的预检、单 PK 提交 CAS。隔离 EXPLAIN 验证 `PRIMARY/uk_material_slug/uk_material_entity` 的 `const/range/ref` 路径。没有在线请求新增查询或每用户扫描；发布固定 23 项、顺序执行、单个事务至多一包，原素材版本/文件/投影写入沿已有受限接口。大 JSON/ZIP 构建、hash 与对象 I/O 在 SQL 锁外，完整快照沿既有维护批次。静态计划与离线回放不宣称十万用户并发验收。

[test_v6_materials_migration.py](../tests/test_v6_materials_migration.py) 在独立 `xiaobai_claim_check_*` MySQL 库和本地 ObjectStore 测试：22 发布/1 归档、旧版本原字节保留、其他素材类型不变、旧会话固定原版本/新会话绑定新版本、重入零上传零重复、全局 revision/归属冲突、对象准备后 CAS 冲突、第二事务失败回滚及前缀续跑、维护锁要求、对象篡改拒绝、完整快照空库恢复及索引计划。测试不会写生产或真实 BOSS。

真实 23 个已准备 ZIP 另在隔离库回放，22 发布、1 归档，revision 2004→2026；第二遍 0 发布、22 已完成；原 41 条历史种子和会话引用保持不变，用时约 4.67 秒。该库的旧描述由当前准确 descriptor 构造版本种子，仅证明发布保留机制，不冒充完整生产历史备份。日志为私有 `.data/source-migration/v6-material-release-tests.log`、`v6-material-corpus-replay.json`。

仍待发布负责人完成：停写后的重新映射/基准差异审核、完整生产快照与恢复校验、真实 BOSS 不可变上传、正式 SQL 发布、Indexer 候选发布及线上真实工具链验收。

## Source 算法测试的精确 fixture

原 32 项 source 算法测试首次在未绑定素材的 DS 工作树执行时 15 通过、17 失败；失败原因是源测试默认扫描本地旧模板并隐式转换，DS 不再提供该运行兼容。已在两个测试类通过 [exact_algorithm_fixture.py](../experiments/video-agent/tests/exact_algorithm_fixture.py) 显式绑定准确视图；缺 provenance 文件明确报错，不跳过测试、不放宽 loader、不修改算法或业务断言。

私有测试视图 `.data/source-migration/v6-ds-algorithm-view` 独立于运行目录，由 23 套转换源候选、7 个准确生产 V5 声明包、额外 `bp_seawater_filter_rewrite` 原包以及 source 角色/平台/共享资源构成；`char_dafeiyu` 覆盖为准确原角色 v2。7 个 V5 包对应 source 同 ID 旧 schema fixture，但 manifest/shots/beats/timeline 有实际差异；额外海水过滤器原包不在当前 23 套源目录中。来源、版本、SHA 与 source 文件字节差异记录在视图 `.v6-regression-fixture.json`，因此本结果称 DS 精确包上的源算法回归，不宣称源数据字节一致。

```bash
TMPDIR=$PWD/.data/source-migration/tmp \
XIAOBAI_DATA=$PWD/.data/source-migration \
XIAOBAI_LIBRARY_SYNC_ENABLED=1 \
VIDEO_AGENT_TEMPLATES_ROOT=$PWD/.data/source-migration/v6-ds-algorithm-view \
VIDEO_AGENT_OWNER_ID=66666666666666666666666666666666 \
VIDEO_AGENT_WORKSPACES_DIR=$PWD/.data/source-migration/algorithm-workspaces \
PYTHONPATH=.:tests:experiments/video-agent:experiments/video-agent/tests:dsh-worker \
.venv/bin/python -m unittest test_source_adapter_signatures test_submission_audio \
  test_audio_redraw_and_voiceless_fixes test_adaptive_templates_and_orchestration -v
```

上述 32 项全部通过，用时 13.483 秒，日志 `.data/source-migration/v6-ds-source-algorithm-regression.log`。6 项发布 SQL 回归全部通过，用时 12.357 秒。生成调用使用既有 fake runner/上传替身，真实本地 FFmpeg 验证原片裁剪、音轨对齐与合片，不调用付费供应商。此 fixture 不进入生产素材库，不冒充正式会话授权。
