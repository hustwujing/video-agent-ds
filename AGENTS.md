# Project workflow

用户要求：本项目每次修改完成后，执行验证、提交并推送 GitHub，然后部署并验证线上结果；无需重复确认。

- 所有同类型服务配置必须完全相同。不得设置实例编号、实例专属阈值或按编号分配余数。每个实例按集群总量除以部署数向下取整，未分配余量保留。
- GitHub：https://github.com/hustwujing/video-agent-ds；Git 工作目录 `/data3/wujing02/video-agent-ds`。
- 线上目录 `/data/wujing02/updream-video-agent-ds` 与 `/data3/wujing02/updream-video-agent-ds` 指向同一文件，Git 工作目录独立。
- 部署前检查任务、备份配置、执行兼容迁移和 Nginx 检查；部署后验证服务与实际配置。
- 前端修改须用 scripts/publish_frontend.py 发布到新的不可变公开目录，再更新 XIAOBAI_INGRESS_FRONTEND_ROOT 并渲染、检查、重载 Nginx。首页与 CSS/JS 由 Nginx 独立服务，不能重新挂到 API 业务限额或重启生命周期上。
- 不提交 `.data/`、凭证、用户数据及日志。
