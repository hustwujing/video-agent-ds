# 前端开发约束

本文件适用于 `frontend/`。先读[根约束](../AGENTS.md)与[统一规范](../docs/CODING_STANDARDS.md)，重点参考[API/SSE/界面](../docs/standards/09-api-frontend.md)、[错误提示](../docs/standards/07-errors.md)、[可观测性](../docs/standards/08-observability.md)。

## 职责与入口

- [studio.js](studio.js) 管工作台展示与交互；[backend.js](backend.js) 管请求和错误；其他页面／资源按现有原生 HTML/CSS/JavaScript 组织。
- 浏览器保存草稿、展示缓存和事件游标；MySQL/API 决定任务是否受理、当前状态、授权和配额。
- 静态页面由 Nginx 的不可变目录提供，不能重新依赖 API 进程启动或业务请求额度。

## 必守协议

- 收到 202 前保留正文、附件和原 request_id；只有 429/503 明确未受理并允许重试时，才按 Retry-After 加抖动重试原请求，隐藏或离线时暂停。
- SSE 仅用于运行任务；排队／空闲使用下发间隔，断线按游标补历史。实时游标不能因浏览旧页倒退。
- 前台恢复、focus 和 BFCache 刷新合并，不能制造重复订阅或请求风暴。
- 按稳定业务 key 更新节点；文字／进度更新不重建图片、视频、输入框或展开面板，不重置播放和焦点。
- 列表按服务端分页读取，浏览器窗口／缓存有界。权限不能只靠隐藏按钮；错误展示机器语义对应的用户文案。
- 产品流程不暴露 SQL/SDK/进程细节；最终失败与内部重试分开，图片失败提供手动重载。

## 验证与发布

- 先 `node --check` 检查改动 JS，再按场景选择[分页](../tests/check_pagination_client.cjs)、[等待](../tests/check_waiting_client.cjs)、[首次恢复](../tests/check_bootstrap_wait.cjs)、[实时状态](../tests/check_live_client.cjs)和[媒体刷新](../tests/check_media_refresh.cjs)回归；浏览器集成脚本先核对环境前提。
- 发布必须用 [publish_frontend.py](../scripts/publish_frontend.py) 生成全新不可变目录，再更新 ingress root、渲染并检查重载 Nginx。按[部署清单](../docs/checklists/deployment.md)检查资源、CSP、Cache-Control、登录、预览、取消与恢复。
- 只改本说明等开发文档不视作产品静态资源变更；真正修改 HTML/CSS/JS 时不得省略不可变发布。
