# 9. API、SSE 与前端

## API 请求顺序

1. ASGI transport/resource limit。
2. 本地速率与并发准入；提交、登录、注册、SSE、读、文件、控制分别计费。
3. Trace/请求体边界。
4. 鉴权和资源归属查询。
5. 业务事务与幂等。
6. 有界响应或流式响应释放额度。

普通写请求不能绕过准入直接查数据库。状态、取消和下载使用控制/资源预留，不能与新提交争光所有槽位。

## API 设计

- 路由返回稳定 JSON 形状和机器错误；异步受理返回 202 + turn/job ID。
- 写接口必须有 request/dedupe ID；同 ID 同内容幂等，同 ID 不同内容 409。
- 资源查询先校验 owner/对话归属；不得依赖前端隐藏按钮实现权限。
- 删除对话先校验 owner 和活动任务，再检查未决生成请求。submitting/accepted/unknown 返回 409，明确提示保留对话、通过任务排查编号核对原请求、确认结束后再删除且不要重复提交；失败的媒体终态不代表外部请求已确认结束。
- Pydantic/服务端同时限制字符串、附件数、文件大小、页大小和枚举。
- 单资源接口不为了列表方便返回整个历史；文件、历史、同步节点、引用均独立分页。
- 新列表优先 keyset cursor；排序必须稳定，并以唯一列收尾。
- 导演 `asset_list` 使用 `after/limit`，返回 `assets/next_cursor`，单页 1–200 条；不得恢复无界列表形状。复制对话按资产 ID 分批，超过 `CONVERSATION_COPY_MAX_ASSETS` 拒绝本次复制，不能截断原数据。
- HEAD/Range/下载保持 HTTP 语义，预览失败给明确重试，不把 MP4 当图片。

## 入口连接保护

- 业务限速／队列／配额仍由 API／MySQL 执行；Nginx 上游连接池只限制物理 socket，使用共享 zone 跨 Worker 计数，按入口部署数均分，零份额不得解释为无限。
- 上游使用有界小 keepalive 缓存，避免拥塞拒绝触发每请求新 TCP 连接及端口耗尽；连接失败／无可用上游以带 Retry-After 的 503 JSON 返回。该路径不得影响独立静态首页。
- 压测统计必须包含连接被重置、未收到 HTTP 响应和未进入 API 的用户，不能只报告被受理请求。物理连接保护与 API 控制预留／SSE／慢文件预算一起验证。

## SSE

- 只有运行中任务需要 SSE；排队和空闲使用低频轻量 activity 查询。
- 建连先鉴权，再占用账号/对话名额，避免他人消耗目标会话额度或探测存在性。
- MySQL 固定期限租约跨 API 计数；本地额度保护单进程。Redis 不保存唯一连接真相。
- SSE 先读取一次历史，从 `Last-Event-ID/after` 游标继续；Redis 唤醒后按 MySQL 游标补漏。
- A 提交、B 持有 SSE 或重连落到另一 API 都必须正常，不要求粘性会话。
- 空闲不持续查 MySQL；运行时兜底 poll 由 `EVENT_POLL_SECONDS` 控制。
- 周期主动重连用于重新鉴权；断开/异常必须释放本地、MySQL 和 broker 资源。
- Redis 不可用时拒绝新 SSE 并退避，已有数据库任务不丢失。

## 浏览器提交与等待

- 发送前把正文、附件和 request ID 存入待提交状态。
- 429/503 保留草稿，按 `Retry-After`（至少 5 秒）加抖动重试原接口；离线/后台暂停。
- 只有收到 202 才清除待提交记录。网络超时继续使用原 request ID。
- 首次页面 503 显示与产品调性一致的等待动画，不显示空白页或只有背景图。
- 等待中的自动消息数量有上限，超出后保留草稿并要求手动操作。
- 所有已受理的导演 turn（用户消息、确认接续、媒体结果、Studio 操作和复制恢复）都必须展示真实系统排队时钟；前一张卡结束到导演接手之间不能出现无状态空窗，接手后改为对应的处理／验收／结果整理阶段。

## 增量渲染

- 进度、文字或列表更新不得重建未变化的图片、视频、输入框和展开面板。
- 使用稳定业务 key 对 DOM 节点 reconcile；保留媒体加载、播放进度、焦点、光标和详情展开状态。
- 相邻导演连续发言只在第一条显示头像，后续保持正文对齐和段落间距。
- 任务中间脚本错误不显示；最终失败卡只显示归一化终态原因。
- 图片/视频加载失败提供手动重试；进度刷新不能触发无限资源重试。
- 大图、视频和下载 URL 使用服务端稳定 API 或仍有效的签名地址，不缓存过期 URL 为业务数据。

## 前后台恢复

- `visibilitychange` 回到 visible、window focus、BFCache pageshow 必须合并触发一次立即刷新。
- 刷新会话列表、当前 activity 和缺失历史游标；同时发生的刷新合并，禁止请求风暴。
- 长时间离线最多按配置补有限历史页；积压过大重建最近窗口，旧历史仍可按需翻页。
- 实时 cursor 与旧消息浏览 cursor 分离，查看旧页不能倒退实时状态。

## 静态发布

- 首页、CSS、JS 由 Nginx 从不可变版本目录提供，不依赖 API 生命周期。
- 前端修改必须运行 `scripts/publish_frontend.py` 到新目录，更新 `XIAOBAI_INGRESS_FRONTEND_ROOT`，render、`nginx -t`、reload。
- 禁止覆盖当前正在服务的前端目录；回退只切回旧目录。
- CSP、nosniff、referrer policy 和 no-cache 头必须保留。

实现锚点：`api/main.py`、`api/pagination.py`、`frontend/backend.js`、`frontend/studio.js`、`scripts/publish_frontend.py`。
