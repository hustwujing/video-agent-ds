# 分镜任务注入声明修正

真实主导演 workflow 曾把任务引用与手写创作字段一起传给 `plan_init`。服务端正确拒绝，随后模型修正成功；原过程失败保留。此前工具说明允许填写 `script_doc`，但只用“不重抄大段分镜”描述任务注入，未明确两种输入互斥。

工具说明、导演系统提示和分镜完成提示现在明确：`storyboard_task_id` 与 `storyboard_revision` 同时提供；引用任务时必须省略 `script_shots`、`script_doc`、`staging_bible`，包括 null、空对象和空数组。已有计划修订用 `plan_patch(stage="script", payload={})`，其他创作修改单独提交。任务产物仍由服务端按原身份及版本注入；正常手写方案继续支持这些创作字段。

本次仅修改声明文字，不修改 `Tools.plan` 校验、schema 字段集合、持久回执、租约、版本、取消、恢复、授权失效或模型请求预算。没有新增 SQL／Redis／网络调用、池或队列，也不增加容量限额；不宣称重新完成十万用户容量验证。`dsh-worker/tools.py` 文件哈希变化涉及原 14 条 SQL 审查绑定，各 SQL 文本、参数、函数正文及 schema/config 依赖逐项比对后保留原执行计划，不把未重跑计划记为新实测。具体对应关系见 [本次 SQL 上下文审查](db-audit/V6_STORYBOARD_INJECTION_SQL_CONTEXT.json)。

本地组件验证共 12 项：8 项既有分镜协议测试和 4 项注入契约测试。后者实际执行现有 dispatcher 的校验分支，但数据库／对象读取为明确本地替身，在元数据恢复边界截停，不执行 CLI、SQL 或供应商调用。覆盖 15 种冲突字段和值、3 种非法修订组合，以及两种合法注入方式可到达后续边界；完成提示检查准确任务号、修订号和明确禁用字段。该测试是普通组件验证，不新增真机 selector 或过程通过声明。

```bash
PYTHONPATH=.:tests:dsh-worker \
XIAOBAI_DATA="$PWD/.data/source-migration" \
TMPDIR="$PWD/.data/source-migration/tmp" \
.venv/bin/python -m unittest test_storyboard_injection_contract test_v6_storyboard_protocol -v
```

发布由根任务统一执行；修改涉及导演工具列表、系统提示及纯分镜协议 CLI 文案。已有在途任务和原失败证据保持原身份，禁止为补齐结果重放原模型请求。本地契约通过只证明声明与执行边界一致，不能证明真实模型永远遵守输入要求。
