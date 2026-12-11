# API 开发约束

本文件适用于 `api/`。先读[根约束](../AGENTS.md)与[统一规范](../docs/CODING_STANDARDS.md)，本文件补充 API 边界。重点参考 [API/SSE](../docs/standards/09-api-frontend.md)、[数据库](../docs/standards/03-database.md)、[安全](../docs/standards/11-security.md)。

## 职责与入口

- [main.py](main.py) 负责登录、对话、消息、附件、历史和 SSE；[studio.py](studio.py)、[materials.py](materials.py) 负责工作台与素材接口；[server.py](server.py) 管理 HTTP 传输预算。
- API 负责验证和受理，通过 shared 领域函数持久化任务；生成、剪辑和索引构建由对应 Worker 执行。
- 首页、CSS/JS 由 Nginx 独立提供。服务入口为 [start](start)，运行配置来自统一加载链。

## 必守协议

- 请求先过速率／并发门，再鉴权和校验 owner；状态、取消、下载保留控制通道。
- 消息优先判级只读 Redis，缺失／故障按普通，不查库或触发回源；原 owner 鉴权和持久受理保留。用户等级与会话任务提示分离，客户端不能提级。
- 消息使用原 request_id 幂等受理；提交事务同时维护事件、引用和投影，commit 后再唤醒。429/503 必须保留重试语义。
- 普通页使用有界字段与稳定游标；历史页只批量补当前页任务状态。SSE 按持久游标恢复，不要求粘性会话。
- 上传远端校验在事务外；提交时锁住 CID/ticket 并复核过期、内容及版本，不能把远端 HEAD 放回锁内。
- 复制附件有总上限并分批读写；超过上限明确拒绝，不能静默截断原数据。

## 验证与排障

- 按改动选择 [API 门测试](../tests/test_api_gate.py)、[容量测试](../tests/test_capacity_config.py)、[读取回归](../tests/check_read_queries.py)、[多 API 验证](../tests/check_multi_api.py)、[专项 SQL 回归](../tests/check_remaining_db_risks.py)。
- SQL／多 API 检查须先确认脚本的隔离库、回滚及服务前提，不在业务库直接试跑写入夹具。
- 排障先看 HTTP 状态、request/trace ID、准入层、SQL 预算和事件游标；503 不自动等于已受理任务失败。入口健康与公开页面检查使用实际部署子路径。
