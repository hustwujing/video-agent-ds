# 登录拒绝原因与登录页透传

## 问题与结果

原 owner 查询在 WHERE 中过滤过期／软删除行，各类拒绝均返回“请先登录”；素材馆和工作台遇到 401 立即跳转，又丢失了响应原因。HTTP 日志只记 401，无法区分缺少凭证和登录失效。

API 现在返回 authorization 阶段的固定错误码、具体中文原因、操作建议和 trace reference：

| code | 已确认原因 |
| --- | --- |
| session_missing | 请求未携带登录凭证；不证明用户从未登录，可能是浏览器未发送 Cookie |
| session_invalid | 凭证长度超出原有上限 |
| session_expired | 原会话记录仍存在且数据库时间已超过有效期 |
| session_revoked | 原会话记录已软删除 |
| session_not_found | 按原凭证唯一键未找到记录；不能进一步断言过期、退出或伪造 |
| session_database_unavailable | 登录状态数据库暂不可读；503，保留当前页面，无需重新登录 |
| session_state_* | 延续缓存认证／超时／连接／读取异常分类；503，不冒充用户掉线 |

登录用户名不存在与密码错误仍共用原“账号或密码有误”，不泄露账号存在性。退出登录仍先完成 Redis 撤销再删除 SQL 会话；已清理的原会话只报告凭证失效，不能从缺行推测退出原因。

## 资源、权限和日志

普通鉴权仍先经入口准入，再按 uk_login_token 单表唯一键读取至多一行；同一次读取得 owner、有效期和删除标记，未增加 JOIN、SQL 轮次、列表或锁。失效行只用于原因分类，不能授权或填充缓存；过期判定使用数据库 NOW(6)。缺少／超长凭证零 SQL、零 Redis；live_owner 有效缓存命中仍零 SQL。有效期清理、缓存 TTL、撤销协议和账号权限边界不变。

在既有 http.server.end 追加固定词表 auth_rejection_reason/error_phase，与现有 trace_id/request_id 关联。SQL 读取异常的日志原因是 session_database_read_failed，具体类型／机器码仍由既有 http.server.error 记录。日志不含 Cookie、token、token hash 或用户名，不额外每次查询／持久化诊断。未知异常保持原 500 语义，不一概改成 401 或可重试故障。

前端解析 401 后只把固定原因码和 32 位十六进制排查编号传至登录页；登录页使用 textContent，不接受响应自由文本／任意 URL 内容。工作台保留原 conversation 参数，503 不跳转。下载 HEAD 预检通过固定 X-Auth-Reason 响应头保留无正文响应的原因。素材馆、导出任务中心、工作台、登录页复用 auth-notice.js；该资源必须进入不可变静态发布清单与独立 Nginx location。

## 跨服务与容量范围

仅 API 鉴权错误和浏览器提示变化；导演、Media Worker、Indexer、网关、任务租约、队列准入、供应商名额、原任务身份和付费重试协议无变更。无 DDL、数据迁移、新配置或新服务。

本次按同负载比较原／新唯一键执行计划与查询耗时，验证真实索引、单行读取、缓存命中零 SQL、缺少凭证零依赖及并发缓存读。它是已有十万到达架构上的局部回归，不能冒充新一轮十万用户全量压测认证。入口预算不变，认证诊断不会产生额外查库和重试。

## 验证与恢复

- tests/check_auth_reasons.py：隔离 MySQL、独立 Redis、HTTP 拒绝和日志关联、过期清理前后、撤销、退出重放、并发缓存、依赖故障、缓存写失败、唯一索引。
- tests/check_auth_notice_client.cjs：真实 Chromium，工作台／素材馆登录跳转、原因与 reference、安全文本、会话参数、登录失败及 503 不重定向。
- 新 case 加入 tests/real_machine_cases.json；原 Activity/SSE、API 门与浏览器回归继续运行。
- 发布前核对活跃任务／外部在途，备份代码、runtime/env、Nginx 和旧前端目录，核验备份哈希与 nginx -t。先提交推送，再部署确切 commit，仅重启 API；按 publish_frontend.py 创建新不可变目录并切换 root、渲染、检查及 reload。
- 发布后以公开入口只读请求验证新 JS/HTML 哈希、未带凭证与不存在凭证的错误码／中文／reference 和日志关联；九个服务健康、实际配置和剩余在途无回归。
- 恢复时还原原 API 文件、runtime/env 与 Nginx 配置并重启 API、reload；无数据库迁移可回退，所有业务数据和任务身份保留。私有 .data/releases 保存发布及恢复证据，禁止提交凭证或用户日志。

隔离微基准各 500 次交替查询：原／新 p95 约 0.122／0.143 ms，中位约 0.107／0.120 ms；新增两列解析有约 0.02 ms 的本地可测成本。两者均 const/uk_login_token/一行、一次往返，在现有入口预算下不改变并发容量边界；不宣称耗时完全相同或覆盖全部生产分布。
