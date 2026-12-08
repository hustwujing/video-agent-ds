# Video Agent DS

等待室、有界队列及集群容量配置见 [deploy/CAPACITY.md](deploy/CAPACITY.md)。同类型服务使用完全相同的配置，根据集群总量和部署数自动计算相同本地阈值。

Video Agent DS 是一个可自托管的视频创作工作台。用户在对话里提交创意、上传素材并确认生成方案。宿主机上的 DeepSeek Harness 负责沟通和调度，沙箱中的 DeepSeek、Claude Code 或 Codex 可以编写脚本、执行剪辑并交付文件。

## 架构

```mermaid
flowchart LR
    Browser[Studio 浏览器] --> API[FastAPI]
    API --> DB[(MySQL 任务与对话)]
    API --> Redis[(Redis 唤醒通知)]
    Redis --> Director[DeepSeek 导演 Worker]
    Director --> DB
    DB --> Generation[外部生成 Worker]
    DB --> Edit[剪辑 Worker]
    Edit --> Sandbox[阿里云沙箱]
    Sandbox --> Gateway[模型网关]
    Edit --> Storage[(对象存储)]
    Generation --> Storage
```

- **对话与进度**由 FastAPI 和 SSE 提供。MySQL 保存对话、任务、抢占租约和事件。Redis 在事务提交后唤醒空闲导演 Worker，数据库轮询提供恢复路径。
- **生成和剪辑**共用任务调度。Worker 查完一轮后释放租约，后续 Worker 可以依托同一个上游任务 ID 或沙箱执行 ID 接手。剪辑完成后校验并归档产物，再回收沙箱。
- **模型网关**为沙箱提供 DeepSeek、Claude Code 和 Codex 的流式模型接口。短期凭证绑定当前执行和调用预算。上线时可配置对应的 Harness 模板、模型和私网网关。

## 本地试跑

需要 Python 3.12 和支持 `SKIP LOCKED` 的 MySQL 8。先创建专用数据库和账号，并导入 `shared/schema.sql`。下面使用数据库名 `xiaobai_ds`，数据库端口 `3306`。

```bash
git clone https://github.com/hustwujing/video-agent-ds.git
cd video-agent-ds
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
mkdir -p .data
cp deploy/runtime.env.example .data/runtime.env
mysql -h 127.0.0.1 -P 3306 -u video_agent -p xiaobai_ds < shared/schema.sql
```

在 `.data/runtime.env` 增加数据库连接配置，把占位密码替换成数据库账号的密码。

```dotenv
XIAOBAI_DB_HOST=127.0.0.1
XIAOBAI_DB_PORT=3306
XIAOBAI_DB_NAME=xiaobai_ds
XIAOBAI_DB_USER=video_agent
XIAOBAI_DB_PASSWORD=replace_me
```

先在三个终端分别运行下列命令。模拟模型可以用来验证注册、消息入队、Worker 领取和前端接收回复。

```bash
# 终端一
.venv/bin/python tests/model_stub.py 9900

# 终端二
DEEPSEEK_BASE_URL=http://127.0.0.1:9900 DEEPSEEK_API_KEY=local-demo ./dsh-worker/start

# 终端三
./api/start
```

浏览器打开 `http://127.0.0.1:3458/`，注册账号后发一句「你好」。对话应收到「小白回复：收到」。

## 接入实际服务

| 能力 | 配置 |
| --- | --- |
| 宿主机导演模型 | 在 `.data/dsh-worker.env` 配置 `DEEPSEEK_BASE_URL`、`DEEPSEEK_API_KEY` 和 `XIAOBAI_DSH_MODEL` |
| Redis 唤醒 | 用 `XIAOBAI_REDIS_URL` 指向各服务共用的 Redis，用 `XIAOBAI_REDIS_PREFIX` 设置键前缀 |
| 对象存储 | 在 `.data/storage.env` 配置 `XIAOBAI_S3_*`。使用 BOSS 直传时另外配置 `XIAOBAI_BOS_*` 和公共 HTTPS 入口 |
| 剪辑沙箱 | 配置 `VIDEO_AGENT_EDIT_SANDBOX_*`、`XIAOBAI_MEDIA_TEMPLATE_*` 和 `XIAOBAI_SANDBOX_HARNESSES`，启动 `edit-worker/start` |
| 沙箱模型网关 | 配置 `XIAOBAI_GATEWAY_BIND`、`XIAOBAI_GATEWAY_*_UPSTREAM`、对应的 `*_KEY` 和沙箱可访问的 `XIAOBAI_GATEWAY_LOCAL`，启动 `model-gateway/start` |
| 外部生成 | 安装 UpDream CLI，设置服务凭证，以 `XIAOBAI_MEDIA_WORKER_ROLE=generation` 启动媒体 Worker |
| 图片识别 | 配置 `XIAOBAI_VISION_HOST`、`XIAOBAI_VISION_MODEL` 和 `BILIBILI_LLM_GATEWAY_API_KEY` |

并发、轮询、租约、超时、预算和上传限制见 [deploy/runtime.env.example](deploy/runtime.env.example)。生产部署示例位于 [deploy/](deploy/)。沙箱和生成链路需要各自的服务凭证与资源模板。

公开仓库包含应用代码、模板引擎、通用配置和模拟模型。模板与角色可按 [模板目录说明](templates/README.md) 添加自有素材。生产素材、运行记录和实际凭证保存在部署环境中。
