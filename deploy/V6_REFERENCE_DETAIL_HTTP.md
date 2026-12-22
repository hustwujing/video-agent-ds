# V6 参考候选详情 HTTP 局部失败

真实参考搜索已完成原 Responses 请求，但其中一个 B 站候选详情 GET 返回 HTTP 412。旧代码把该返回包装为通用 RuntimeError，越过候选富化的局部失败处理，导致整个搜索失败。HTTP 状态只能证明详情未取得，不能证明网站为何拒绝，也不能证明应当重试或绕过限制。

## 本次处理边界

`web_research._fetch_bilibili_view_detail` 对已返回的非 200 使用专用 `_BilibiliDetailHTTPError(status)`。可选富化只定向捕获此异常及原有网络/解析异常；没有扩大到通用 RuntimeError、取消、失租或 OperationError。

| 调用入口 | 非 200 的处理 | 不允许的替代行为 |
| --- | --- | --- |
| 主搜索候选富化 | 相同准确 BVID 在本轮 WBI 中存在时，复制其原元数据；否则跳过该候选；记录 partial warning | 不猜标题、来源、cid，不再次调用 Responses |
| 直接链接识别 | 返回原有 fetch_error、空候选及明确用户提示 | 不把未读取详情的链接当已核验候选 |
| 补充标题详情富化 | 跳过该次缺详情候选；保留 warning | 不从仅有 BVID 的提示构造元数据 |
| 已确认参考分析且缺 cid | 专用异常继续传播，任务失败 | 不猜 cid、不换参考、不跳过真实媒体获取 |

WBI 字典中原 URL、标题、作者、时长、来源字段原样保留；已有的排序分数仍按原规则计算。该 GET 的 side_effect_state=none 只描述只读元信息请求，不能覆盖同任务已经完成或未知的模型账本。原 Responses 已完成的事实、原请求身份和预算保持不变。取消/lease 及 unknown 继续走原中断路径，不调度未提交的依赖。

## 日志与资源

子进程记录 `reference.detail_unavailable`，包含实际 status、固定 error_code=`reference_detail_http_error`、error_phase=`reference_metadata`、reason=`bilibili_detail_http_non200`、side_effect_state=`none`、retry_limit=0。宿主 `_forward_child_line` 只接受精确事件和合法整数非 200 状态，重建固定字段并沿用宿主原任务身份，不接收子进程覆盖身份、正文或 URL。

没有新增 SQL、配置、线程池、模型请求或重试。详情响应仍限 2 MiB；主搜索详情超时仍为 5 秒，其他详情调用默认 10 秒，沿用原任务期限与取消检查。主搜索最多处理 max_candidates+6 个准确 BVID，池最多 6，沿用共享搜索预算。影响统一媒体 Worker 的参考搜索/分析 CLI 日志；其他媒体 CLI 的既有白名单分支不变。此次不是新的十万用户容量认证。

## 验证与发布

`tests/test_v6_reference_detail_http.py` 使用随机 loopback HTTP 服务，真实发送 WBI、详情和 Responses 夹具请求。验证 412 保留原元数据和 provenance、无元数据不造候选、200 使用真实详情、400/401/403/404/429/500/503 专用分类且不重试，以及实际详情响应后的取消、失租、unknown、其他 RuntimeError 继续传播；每次断言请求数量。Responses 是隔离 HTTP 夹具，不是付费模型或公网站点验收。

`tests/test_cli_remote_environment.py` 通过真实子解释器 INFO 日志验证宿主转发保留实际 412、原宿主 job、固定原因及 ERROR 级别，拒绝非法 status、近似事件名和敏感正文。相邻搜索迁移与真实隔离 MySQL 取消套件检查 unknown 不启动备用模型、原兄弟请求排空、后继不再提交。

本轮验证通过 31 项：详情 HTTP 8、CLI 环境/转发 7、搜索迁移 10、隔离 MySQL 搜索取消 6。Python 编译、规范检查与 diff 空白检查通过。隔离 SQL 套件保留原过程 hook 输出；此处没有把组件通过升级为线上完整过程验收。

验证日志保存在私有 `.data/source-migration/v6-reference-triage/`，不入 Git。原真实失败任务及验收报告保持失败；本修复不重放其模型请求、不重发原任务、不自动上传替代参考。发布由主代理统一提交、部署及核验；本说明不代表已部署或公网站点恢复可用。

## 直链和补充检索的验收

直链识别中的候选记录与诊断函数使用不同名称。B 站短链解析失败、详情拒绝和普通网页读取错误都必须能记录诊断。详情失败沿用 fetch_error，保留来源、结构化状态或 API 码、安全提示和可执行的下一步。已识别的失效稿件仍用 not_found。API 拒绝不复制响应正文。主搜索、追问和角色补充检索的可选详情失败不得抹掉已有候选。只有已经确认的原片分析需要强制取得缺失的详情，取不到应明确报错。

只滚动 Media Worker 两实例，子进程随作业加载，不修改配置、数据库、队列、请求限额、模型或入口。发布前核对在途租约、检索模型账本和清理任务，备份环境与代码，检查数据库兼容性和 Nginx。逐实例更新，核对在途任务的原身份、通知、已发外部请求和清理结果。回滚使用同一方式还原旧文件并逐实例排空，旧版可能重新出现诊断失败，不得回放用户请求。

tests/test_v6_reference_detail_http.py 使用受控 HTTP 响应验证 BV、AV、短链和一般网页分支。检查 HTTP 412、429、503、安全摘要、结构化状态、调用次数、可选候选及取消和失租。结合 tests/test_v6_search_error_publication.py 检查任务事件和历史保留提示。隔离测试不证明公网来源已经恢复。

## 412 风控识别与验收

仅对原详情地址的 412 读取拒绝页，压缩和解压各限 64 KiB，读取间检查 2 秒期限。日志摘要按成功读取的解码内容计算，空摘要不能证明上游返回空正文。宿主校验状态、类型、大小、摘要及固定 rejection 标签。确认风控时保留原候选，提示详情被拒，同一检索跳过后续可选补查。未知模板、损坏或超限响应保留 412，原因未确认。其他检索不共享拦截状态。无数据库或配置变更。发布后核对 Worker 日志及直接链接提示，回退时一并恢复 CLI 与共享模块。

XIAOBAI_BILI_SEARCH_DETAIL_ENABLED 默认 1。当前环境在 Media Worker 配置中显式设 0，仅关闭候选可选补查。恢复为 1 后重启同类全部实例，并验证预发搜索、直接链接、候选元数据和拒绝提示。
