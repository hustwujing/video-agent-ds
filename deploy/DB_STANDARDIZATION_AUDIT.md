# 数据库标准化逐条 SQL 审计

后续整改状态：用户确认允许停服、无需旧运行协议兼容且必须保留数据后，已实施统一整改；具体最终行为、迁移步骤、验证与代价见 [统一整改记录](DB_RISK_REMEDIATION.md)。本文保留初次审计时的发现和测试基线，以下“未封闭”描述是当时状态。

审查日期：2026-12-10。范围：所有非测试 Python 中的 execute/executemany/executescript、独立 SQL DDL，以及所在函数、上游授权、事务、租约、异常和外部副作用。SQLite 缓存、已停用的独立剪辑 MySQL 路径和运维脚本也保留在清单中，没有只抽查新写的 SQL。

逐条清单：[CSV](db-audit/SQL_REVIEW.csv)、[JSON](db-audit/SQL_REVIEW.json)。最终 **548 个审查单元，47 个文件，无待代码复核条目**。548 包含调用点与独立 DDL 定义，不表示548条互不重复的运行查询；executescript 内三条 SQLite DDL 在 sql_substatements 单列。动态 SQL 保留原表达式、固定分支/白名单和包含函数，未将未知参数展开成无限条查询。

基线固定为已上线 `ccd8d67`；另追审 `bc7df28` 准备恢复变更及本报告同提交整改。期间源码变化按 SHA 拦截并重审，不把旧文件结论直接算给新版。每条记录列出 SQL、文件/行、函数、参数表达式、文件哈希、六维影响、问题编号、验证依据和执行计划状态。

## 一、并发

- 已修复：完成对话的墓碑投影不能重新入队（`7406c05`）；MySQL SET 从左到右赋值导致 eligible 重复应用计数 delta；领取等待被消息事务锁住的对话（`ccd8d67`）。
- 本批修复：引用校准只把旧分页扫描作为候选，锁定 version usage 后重计真实引用，避免覆盖并发 pin/release；GC 在同包 entry 锁和 version usage 行锁下再次核对引用；包借用在放开 entry 锁前取得 SH 文件句柄。
- 本批修复：同 CID/task 的临时素材视图改为每次操作独立目录，避免并发读取互删目录。
- 证据：旧版5项新增调度用例失败，修复后11项真实MySQL回归通过；并发引用注入由真实active=1/存储0改为1/1；GC注入不再删除刚被引用的包；读取FD释放前不可GC、释放后可正常回收。
- 未宣告解决：跨包缓存空间预算仍是检查型而非原子预留；需要在提高下载并发/接近磁盘上限前补充预留机制与压力测试。

## 二、租约

- 已修复：conversation 与 director projection 心跳在同事务、同token下更新同一截止时间；投影token失配则回滚权威续期。旧token不能借新projection续命。
- 已验证：Worker重启、过期运行恢复、账号/全局配额、同对话串行、锁定对话跳过。
- 本批隔离：业务检索改用 SQL 已提交的物理 collection，旧leader晚返回的 alias 操作不能重定向查询。故障证据是**真实MySQL + 模拟外部alias**，不是实际Milvus故障压测。
- 保留风险：旧leader对同一个物理collection的迟到增量写仍不能仅靠SQL token取消，周期checksum只能事后修复；准备恢复中的 retire 外部调用和迟到SDK返回，需要allocation epoch/固化清理目标的专项验证。这两项不冒充已封闭。

## 三、流程推进

- 已修复：软删除队首复活；推进到后续消息时deadline按原created_at计算，不重新获得完整等待期；eligible按更新后的真实计数计算。
- 本批修复：素材详情先取完cache结果再执行node SQL，避免同cursor结果被覆盖。
- 本批修复：Indexer target以一个REPEATABLE READ快照读取revision和change_id，避免拼成不存在的发布前沿。
- 对未知上游提交保持保守：无task_id的unknown不能为释放名额而直接重提。原执行身份、回执、取消和continue_after语义均逐条核对。
- 增加只读一致性检查脚本 `scripts/audit_db_projections.py`；它不修改数据或重放任务。过期无活动task的残留lease为warning，活跃孤儿lease或head/count/token不一致为error。

## 四、查询性能

线上41张表、160个预期索引均存在。286份静态执行计划生成成功；其余分别是146个动态模板、65个不适用EXPLAIN的语句、45项DDL、6个旧独立库语句。静态计划使用隔离空库/示例参数，只证明语法与访问路径形态，**不冒充真实数据分布性能**。动态分支的事务和索引边界已代码复核，但未宣称每个分支都有独立负载实测。

隔离库实际加载100000个活动对话、10000条素材后：

| 场景 | 样本 | P50 | P95 | 最大 |
|---|---:|---:|---:|---:|
| 导演领取 | 120 | 5.964 ms | 8.054 ms | 22.003 ms |
| 全局对话准入聚合 | 15 | 84.750 ms | 159.602 ms | 159.602 ms |

16路并发在全局额度3下准确领取3个，无重复对话。测试使用同一MySQL服务的独立数据库，数值会受当时共享服务器负载影响，不能当独占硬件SLA。

**容量边界：**领取已投影化，但准入仍在分类锁内对活动任务做COUNT/SUM/MAX。当前较小队列上限限制了工作集；若配置到10万活跃队列，此处仍是串行瓶颈，增加API进程无效。后续应设计有事务生命周期和对账的准入计数，而非直接删除准确性检查。

其他已登记成本：上传确认在CID/ticket锁内做远端HEAD验证、复制对话全量资产、工具asset_list全量读取、登录全量过期会话清理、24h finished_at报告缺专用索引、管理snapshot全历史驻内存。它们有明确调用边界/风险，未因“无JOIN”就标成高性能。

## 五、业务逻辑

- 本批修复：旧会话已绑定X时，catalog_get返回X的不可变说明，不把Y说明与X素材混用。
- 本批修复：缓存hit先比对SQL SHA及canonical路径；不因再次下载空间预留拒绝已缓存内容，也不为hit扫描整棵目录。
- 本批修复：搜索写后核对实际doc_key集合，MySQL ai_ci合并大小写/重音键时整事务拒绝，避免doc count/checksum失真。
- 本批修复：CREATE conversations补齐仍被API/计划/回填使用的library_revision；空库API create通过。现网旧列存在不能证明初始化链路正确。
- 保持：owner冗余字段由服务端父对话派生；确认卡绑定workspace/shot scope；取消不能被旧产物覆盖；job级预算跨用户修订保留，旧请求可结算原预留但不能重获授权。不能机械给所有UPDATE添加当前execution条件而破坏合法账本结算。

## 六、其他影响与运维

- DDL归档RENAME不可依靠后续DML rollback撤销；迁移必须停写、备份、核对并演练恢复。material V2已有quiet检查，但它不是写入隔离。
- director投影迁移不是通用repair：部分活跃投影会skip，只有墓碑时重跑INSERT可能撞唯一键。不要为了修一条队列在线执行全量迁移。
- 回填`--apply`缺少强制quiet/CAS，必须离线；不在本轮对生产执行破坏性迁移试验。
- 存储盘点仅report_only；当前忽略部分嵌套preview且未细分BOS/S3命名空间，结果不能当作GC授权。
- 扩展对账发现10条无活动turn但残留lease的历史记录，均已过期，标题为测试会话；不占当前运行额度。未将它们直接清除或误判为当前队列故障，私有详情不入Git。
- 所有同类实例仍使用相同配置；新增SQL是PK/精确版本范围或后台校准查询，不引入实例编号/专属阈值。前端未修改，Nginx静态发布不受API重启生命周期影响。

## 验证与使用边界

- 现有77项单测、11项真实MySQL调度回归。
- 6项真实SQL整改回归：fresh create、引用并发、发布前沿、X/Y、cache hit、collation rollback。
- 3项SQL/文件/模拟外部边界回归；2项view隔离单测已包含在现有单测中。
- 100k负载与16路争抢、41表160索引核对、548项逐条审查。
- 可复跑脚本：`tests/check_db_standardization_regressions.py`、`tests/check_db_standardization_boundaries.py`、`tests/benchmark_db_standardization.py`。它们仅创建/删除自身的隔离测试库，不调用模型或BOSS。

逐条审查完成不等于所有风险消失。上面列出的外部旧写、准备清理epoch、10万准入、离线迁移和历史运维成本仍是明确的后续整改/验证项。不存在“全部SQL实测通过，所以全面安全”的结论。
