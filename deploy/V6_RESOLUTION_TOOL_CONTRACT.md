# 计划与合片分辨率工具契约

真实导演验收中，第一次计划调用携带 CLI 不支持的分辨率，产生 `cli_arguments_invalid`；随后改参成功不覆盖该过程错误。原会话、调用和日志保留在私有验收证据中，本修复不重放模型或原任务。

`plan_init` 和 `post_assemble` 的 `resolution` 现在明确声明字符串枚举 `480p`、`720p`、`1080p`，工具描述同步说明允许值。已有工具验证在 SQL、CLI 和异步任务受理前拒绝其他值，保持 `invalid_input/input_validation/none`；不会静默改大小写、裁剪空白或把尺寸表达式转换成其他分辨率。

参数仍可省略。计划初始化继续采用 CLI 的 `DEFAULT_VIDEO_RESOLUTION`；合片继续不指定覆盖值、沿用原配置。合片 CLI 内部的空字符串默认哨兵不作为工具显式分辨率值暴露。不改变已编译方案、报价、历史授权、Take 或已有任务。

针对性验证：[工具与实际 CLI 参数解析合同](../tests/test_resolution_tool_contract.py)。覆盖两个工具全部合法值原样传递、省略默认、不合法格式与类型在首次 SQL 前拒绝，以及 CLI 自身拒绝不支持值。CLI 后的实际编译／合片执行使用替身隔离；此验证没有数据库、模型、供应商或媒体执行，不计为新的云端业务通过。

```sh
PYTHONPATH=.:tests:dsh-worker:experiments/video-agent .venv/bin/python -m unittest tests.test_resolution_tool_contract -v
```

合入其他窗口提交后，运行实现与 [导演分辨率参数约束](DIRECTOR_RESOLUTION_CONTRACT.md) 一致：除枚举声明外，校验错误列出允许值且不回显原输入。14 条 SQL 及所在函数保持原样，准确文件绑定见 [参数错误说明审查](db-audit/DIRECTOR_ENUM_REASON_SQL_BINDING.json)。本文件补充实际 CLI 参数解析合同测试，不重复提交旧声明版本的文件摘要或冒充重新执行 SQL。

部署按现有导演服务发布流程同步全部同类型实例；MCP 新工具清单和原生 Harness 恢复清单须读取该声明。无需数据库迁移、前端发布或供应商任务重提。根发布编排负责提交、推送、部署及线上验证；原真实验收过程错误仍保留。
