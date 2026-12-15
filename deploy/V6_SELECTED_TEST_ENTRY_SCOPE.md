# V6 私有全量入口的精确选择范围

r4 预审发现三个公开 suite 有意只登记模块中的一部分方法，但旧私有编排使用空参数执行整个脚本，造成实际运行范围大于声明。本修正只生成私有启动器的有效参数覆盖，不修改这三个测试文件、公共 manifest、Case ID 或原方法。

| 原 r3 unit | 脚本／目标类 | 默认实际加载 | 声明并显式加载 |
| --- | --- | ---: | ---: |
| 68 | `tests/test_task_activity.py`／`TaskActivity` | 15 | 4 |
| 69 | `tests/test_task_contract.py`／`RuntimeTests` | 21（含其他类） | 1 |
| 86 | `tests/check_generation_scope.py`／`GenerationScope` | 13 | 7 |

这三个模块不是单纯继承了多余方法，类自身也包含未登记的普通单元测试。不能添加全局 `load_tests` 过滤默认发现，否则会减少 `python -m unittest <module>` 的普通回归覆盖。原默认发现、父类／借用夹具的 setUp/cleanup、业务断言以及所有未登记方法完整保留；专用编排只传声明的 `Class.method` 参数。额外 `-v` 仅用于诊断，不改变选择范围。

私有文件 `.data/source-migration/v6-selected-entry-scope/effective-args-override.json` 包含原 catalog SHA、脚本 SHA、原 unit/command/Case ID/selector 和精确有效参数。r4 应按 command 与原 Case ID 集合匹配，并核对固定 CLEAN 的源码 SHA；不可仅凭旧 unit 序号套用。该覆盖只影响这三个启动单元，不改其他批次，也不覆盖原 r3 结果。实际 loader 的 `load-68.json`、`load-69.json`、`load-86.json` 证明默认仍为 15/21/13，显式为 4/1/7，且每个显式方法均属于对应类并仍存在于默认集合。

本地隔离执行结果保存在同目录 `unit-{68,69,86}-process.json`，均 exit 0、完整输出、原 unittest 分别运行 4/1/7 项。代码进程使用真实本地子进程／临时文件；runtime 的 Harness 回调和 provider 查询使用原受控替身；SQL 用例保留原随机自有数据库的创建与清理。未调用真实模型、云沙箱、供应商或生产数据写入。

首次 unit86 有 3 个 selector 的 unittest 行被中间日志拆开，公共 runner 保留 `selector_outcomes=null`，没有根据 suite 退出码伪填逐项成功。仅这 3 个方法再次在自有库中诊断，使用既有私有 TextTestResult 回调输出实际业务结果；`unit-86-missing-callbacks-process.json` 记录三项真实通过。原报告不变，重复执行不增加唯一 Case 数。

12 个唯一声明 Case 的业务已验证；过程判定仍全部 `needs_review`。unit68/69 缺完整过程 hook，unit86 还存在未归属过程错误，不能因入口范围修复或最终业务成功改为过程 passed。各次完整原输出、字节摘要、既有 policy 判定和报告均保留；本次不补造过程 claim，也不改故障政策。

三个原测试文件在验证前后 SHA 一致。该修正不涉及产品代码、DB 结构或在线服务，无需生产迁移或重启；发布负责人将私有有效参数应用到固定 CLEAN 的 r4 启动计划，并继续按原过程门槛评估结果。
