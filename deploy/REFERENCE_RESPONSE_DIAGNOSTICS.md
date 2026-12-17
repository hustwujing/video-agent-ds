# 只读来源响应解析诊断

旧日志将 JSON 损坏、缺字段和类型不符统一记录为 invalid_response，丢失原解析阶段和异常类型；子进程转发也只保留粗分类。历史记录不能据此断言上游返回了风控页、空内容或某个状态码。

## 实现与影响

- `media_crawler` 的 bootstrap、nav、视频／文章搜索使用同一有界响应诊断；原 HTTP 期限、读取上限、WBI 缓存、调用次数和部分结果语义保留。非法 UTF-8 不再被 bootstrap/nav 静默忽略；解压错误归为解析错误，EOF、zlib 损坏和过深 JSON 也有明确诊断。
- `shared.reference_response` 只提取固定标签、类型、大小、哈希和解析位置。八个路径为 root、code、data、result、wbi_img、img_url、sub_url、b_3；不复制响应值、任意键名、错误正文、请求 URL、Cookie 或查询。类型缺失与 null 分开，200 状态保存在 response_status，公开 http_status 保留原拒绝语义。
- CLI → `shared.business` → Media Worker 使用相同白名单重新校验 response_diagnostic；任务身份由父 Worker 绑定。原 reference 对应的私有 discovery-failures.jsonl 同时保存结构诊断，沿用 16 KiB 单条、4 MiB × 3 轮转、50ms 锁预算及最多 16 组去重。诊断保存失败不覆盖业务结果。
- 无新增 SQL、Redis 操作、队列、服务、配置、状态迁移、模型调用或付费请求；没有新重试。仅两台 Media Worker 的运行路径受影响；API、导演、Indexer、网关与前端无协议变化。

## 资源和恢复检查

响应仍最多 2 MiB（bootstrap/nav 原为 512 KiB），解压最多 4 MiB。只检查固定八条路径、最多 64 个响应头和前 256 字节格式，新增摘要小于 2 KiB，不保留原始体到日志。每次失败只输出原失败事件并复用原私有证据，不增加远程读取或轮询。该证据不是十万并发用户容量认证。

取消、租约丢失、未知 OperationError 及无关 RuntimeError 穿透；失败没有远程副作用，不释放或重提任何原供应商请求。进程退出后使用原任务恢复机制，诊断不能改写终态；重复日志不构成重试授权。发布前确认在途及租约、备份代码和配置、检查 Nginx；同步确切已推送提交，仅重启两台 Media Worker。恢复检查核对全部服务、实际配置、任务／租约／供应商在途、索引 lag、文件哈希及新针对性用例。回退恢复备份代码并重启相同服务；无需数据库回退。

## 验证范围

新增 `RM-REFERENCE-RESPONSE-DIAGNOSTICS-001`，真实 loopback HTTP、15 个实际 CLI 子进程读取：13 个故障（HTML、乱码、坏 JSON、根数组、code 缺失／字符串、result 缺失／对象、data 数组、空响应、截断 gzip、过深 JSON、解压超限），前后各一次合法空结果。每次仅一次 GET，断言解析字段、私有 reference、公开结果、父身份、过程错误和工具调用路径；不访问公共网站或付费供应商。该 Case 登记后集合为 1043 条，登记不表示全量执行通过。

其他针对性验证覆盖 bootstrap/nav、真实 HTTP/API 拒绝、有效匿名签名键、取消／丢租约／unknown、诊断存储失败、恶意子字段过滤和公开结果不泄露正文。原数据库完成与历史展示 Case 继续用于检查诊断不进入公开结果。

发布前验证：46 项组件／协议／manifest 测试通过；新 Case 严格过程验收 1 passed、0 failed/needs_review；隔离 MySQL 的原完成／历史展示用例通过。规范链接检查通过，1198 条 SQL 及所在函数与基线逐项相同。没有执行整套 1043 条或真实上游故障重放；当前验证只覆盖本次修改的受影响路径。

全库 SQL 审查门禁在本次基线 0086d68 上已有 `SQL inventory changed`，本次不刷新或伪造历史审查。仅检查本次变更未增删 SQL、SQL 所在函数不变；既有全库门禁债务仍需独立处理。原 manifest 生成器对三条供应商进度 Case 的描述存在漂移，本次保留原登记，只新增本次 Case。
