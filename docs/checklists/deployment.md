# 部署检查清单

## 发布前

- [ ] 沿用[后续升级默认规则](../standards/12-testing-release.md#后续升级默认规则)：允许停机/改表/转换历史数据，保留历史与原外部任务身份，不引入无必要的旧代码兼容层；升级范围、时间、针对性 Case 和用户测试停止条件已记录。
- [ ] 本次 commit 已通过目标测试，staged diff 不含用户无关修改。
- [ ] GitHub push 成功并核对远端 main commit。
- [ ] 部署源为已验证且已推送的确切 commit，无待补交的运行代码；不得先发布候选再补提交。
- [ ] 列出受影响的 API、导演、编辑、生成、Indexer、网关、Nginx/前端。
- [ ] 查询 queued/running、有效租约、provider accepted/unknown、sandbox cleanup。
- [ ] 明确哪些任务等待完成、哪些可恢复、哪些必须停止。
- [ ] 备份正式 runtime/service/storage 配置、当前代码和入口配置。
- [ ] 数据库变更已通过 [数据库变更清单](database-change.md)。
- [ ] 跨服务影响矩阵及消息／沙箱／生图／生视频入口实效证据完整；相关十万用户容量基线、验证范围和缺口已记录，不变量破坏或未解决的容量退化不得放行。
- [ ] Nginx 当前配置先 `nginx -t`。

## 数据库变更（如适用）

- [ ] 停 API、全部导演/媒体 Worker、Indexer、网关等写者。
- [ ] 验证无其他数据库连接并取得维护锁。
- [ ] 生成完整数据库快照和 manifest/hash。
- [ ] 执行迁移，校验行数/摘要/索引/触发器/引用。
- [ ] 先启动依赖和 Indexer，等待 readiness/revision 追平，再启动业务服务。

## 代码与服务

- [ ] 线上目录同步到同一 commit；不覆盖 `.data/.venv/.w` 和用户数据。
- [ ] 依赖和 systemd unit 有变化时先安装/daemon-reload。
- [ ] 同类型实例使用相同代码和配置；无临时实例编号或专属额度。
- [ ] 按依赖顺序 restart，检查每个 unit active、PID、启动时间和错误日志。
- [ ] 读取实际配置值验证，不只查看 example。
- [ ] 生产者／消费者的消息、状态、缓存键和执行协议一致；全局额度未被副本放大，接续／重试／恢复不绕过准入，取消／失败／清理正确释放。

## 前端（如适用）

- [ ] `publish_frontend.py` 发布到新的、此前不存在的版本目录。
- [ ] 更新 `XIAOBAI_INGRESS_FRONTEND_ROOT`。
- [ ] `render_ingress.py` 生成入口配置，复制/保留等待页资源。
- [ ] `nginx -t` 成功后 reload。
- [ ] 首页、JS/CSS、登录、Studio、素材馆返回 200 且来自新目录。
- [ ] reload 返回不代表新 Worker 已接管；在有界时间内以只读请求核对新目录资源哈希，超时恢复原目录/入口配置，不将首个旧响应或一次 200 当作发布结论。
- [ ] CSP、Cache-Control、预览和首次 503 等待页正常。

## 线上验收

- [ ] `/healthz`、`/api/limits`、`/api/admission` 与鉴权接口正常。
- [ ] 新消息受理、幂等重试、状态、SSE、断线恢复、取消和下载正常。
- [ ] 本次目标 case 最终成功或产生预期明确失败。
- [ ] 数据库状态、事件、产物数量/hash 和前端展示一致。
- [ ] 旧/新沙箱、临时目录、lease、provider attempt 和 cleanup 无残留。
- [ ] 无活动任务异常积压；MySQL 连接/锁、API P95、错误率无回归。
- [ ] 线上关键文件 hash 与 Git commit 一致。

## 回退与报告

- [ ] 保留上一代码、前端目录、配置和数据库归档。
- [ ] 回退步骤已明确；数据迁移不能靠 Git 回退假装撤销。
- [ ] 最终报告包含 commit、测试、部署服务、实际配置、线上证据和残余风险。
- [ ] 未完成的 push、迁移、cleanup 或线上验收必须明确标为未完成。
