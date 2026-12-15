# 接续报价与原付费 Take

本修复基于 `4787921`。原实际父镜头已完成，但报价工具只恢复 JSON，旧接续 dry-run 仍读取父视频并抽尾帧；失败的 `video_results` 还会被直接计入报价。真实 `Tools.quote → run-generation --dry-run` 在自有本地对象夹具复现三项失败：外部完成父、同批 pending 父、无可用路由仍产生价格。私有原始记录保留在 `.data/source-migration/v6-continuation-quote/before.log`，后续成功不改写原失败。

## 最终契约

- 报价不是提交或授权。接续 dry-run 仅校验有界 DAG、准确外部父的已完成 selected Take、原 task/version/path，以及工作区 manifest 中该原文件的 SHA256/正整数字节记录；不下载父视频、不计算视频正文摘要、不抽尾帧、不上传、不创建 Take。
- 同批父必须先在本次 dry-run 成功，再报价其子。仅本次内存中的成功前驱集合可满足此条件；旧完成 Take 不替代待重新生成的父。失败父阻止子报价，不能制造模拟 Take 并写回方案。
- 保留既有 `preprocess_run_media` 的引用归一化、参数与音频处理，不顺带改变其他媒体路径。报价临时工作区仍只恢复 JSON；本修复取消的是接续分支对原父视频的文件处理。既有路由/明确时长校验继续执行，并拒绝明确要求参考视频却没有任何原视频绑定的对象。报价不冒充媒体内容或远端可用性验收。
- `Tools.quote` 要求 `ok=true/dry_run=true`、无 halted/blocked、每项 completed/dry_run、结果数量有界、编号已知且不重复，显式请求范围必须完整相等。任一失败不产生可审批金额。用户错误只使用固定原因白名单和失败/阻塞数量，不返回供应商错误正文。
- 实际执行不走报价前驱集合，继续要求原 Take 文件、原 SHA/尾帧绑定、原媒体 job/lease、原确认范围和 SQL provider 请求账本。取消、scope 变化、原请求未决不能因重新报价复活授权；父已 consumed 授权仍只作历史。

## 验证

`tests/test_continuation_quote.py` 新增 10 项全部通过：实际 CLI 的 metadata-only 正向、同批依赖、坏/缺 Take、缺原对象摘要、缺父/必需视频、失败父、空路由、部分/重复/未知结果、安全错误、scope/consent 不变、真实执行缺文件与 SHA 变化拒绝。原失败日志、10 项日志、13 项联跑日志和独立过程报告均位于上述私有目录。

联跑原 `check_v6_continuation_execution` 9 项、`check_generation_scope` 中脚本确认/错误 scope 与原 provider 回执保护 2 项，以及 `test_generation_quote` 2 项：13 项通过。SQL 夹具先创建随机自有数据库，结束删除该自有库；上游生成、上传、下载均为既有受控夹具，FFmpeg/对象/SQL 实际执行。不能以该结果宣称真实供应商或十万并发通过。

复现新增合同：

```bash
PYTHONPATH=.:tests:dsh-worker .venv/bin/python -m unittest test_continuation_quote -v
```

隔离 SQL 联跑使用已有私有 MySQL 管理环境及随机数据库夹具：

```bash
TMPDIR=$PWD/.data/source-migration/tmp XIAOBAI_DB_HOST=127.0.0.1 \
XIAOBAI_DB_PORT=13307 XIAOBAI_REDIS_URL='' XIAOBAI_DATA=$PWD/.data/source-migration \
PYTHONPATH=.:tests:dsh-worker .venv/bin/python -m unittest \
  check_v6_continuation_execution \
  check_generation_scope.GenerationScope.test_video_requires_script_consent_and_bad_scope_never_consumes \
  check_generation_scope.GenerationScope.test_provider_original_receipt_survives_scope_change_and_forbids_new_paid_target \
  test_generation_quote -v
```

端口不是隔离凭据；上述测试通过随机库名隔离，禁止将其替换为生产业务库。9 项接续另由统一 `run_unit` 独立采集实际过程，9 项 business/过程 gate 均 passed；结果见私有 `execution-process.json`，不根据普通 unittest 成功推断过程通过。该过程证据仍只证明自有 SQL/FFmpeg 和受控供应商夹具，不证明云生成。

## SQL 与发布

没有新 SQL/列/索引/网络入口。`Tools.quote` 无 SQL；原 14 个 tools SQL 调用点的语句、参数、所属函数及公共依赖 SHA 逐项完全一致，仅所在文件 SHA/行号变化。executor 无 SQL 调用点。精确源绑定见 `db-audit/V6_CONTINUATION_QUOTE_SQL_BINDING.json`，最终 JSON/CSV 同步，不用新结论替换原执行计划。

保持原 API/导演/媒体协议，提交推送后同步确切代码并按既有部署规则恢复服务。部署不重发原父任务；先只读 observe 原父，再在原恢复入口的独占 claim、准确 scope、有效原租约和新 child 预算内提交一次子镜头。失租、取消或原未知请求出现时拒绝，不能为赶验收重新建立付费身份。无数据库迁移、存量重写或前端发布。
