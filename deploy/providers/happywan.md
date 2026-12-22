# P1 百炼 HappyWan 标准版路线探测记录

2026-12-22，项目基线 `cf4bc78`，参考仓库 `sandbox-harness-platform-parallel-ali@aea2785`。记录人 P1 调研组，发布负责人待指定。北京候选路线 H1（取证编号）为 `needs_review`。已按授权探测参考网关，尚未登记生产账号、适配器、能力与合同价版本。所有模式禁止新请求使用。

## 身份与协议差异

- [项目旧配置](../../shared/generation_profiles.py)标识 `happywan`，却包含 `mode=prime`、`sound`、20000 字符限制、模板比例继承与时长取整裁剪。原片视觉换角映射编辑，另两种玩法映射参考。必须重新核实业务意图、修订参数和报价后再确认。不得自动转换为优速版或沿用旧授权。
- [百炼 API](https://help.aliyun.com/zh/model-studio/happywan-video-generation-api-reference)区分 `happywan` 与 `happywan-prime`。本轮仅标准版，地域、工作空间域名、凭证和模型需匹配。北京官方路径为 `POST https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api/v1/services/aigc/video-generation/video-synthesis`，Bearer 鉴权，`X-DashScope-Async: enable`，传 `model`、`input`、`parameters`。GET 同域 `/api/v1/tasks/{task_id}` 查结果。
- 参考仓库 `src/sandbox_harness/services/media_worker/media_worker.py` 使用标准版，经内部网关，与其他视频路线共用视频密钥配置项。需分别核验各端点授权、是否改写错误和重放 POST、共享限额、账单归属。直连和网关独立注册，禁止凭据跨域复用及失效后换路重发。

## 能力矩阵

依据[官方指南](https://help.aliyun.com/zh/model-studio/happywan-guide)及[接口说明](https://help.aliyun.com/zh/model-studio/happywan-video-generation-api-reference)，与参考契约 `src/sandbox_harness/common/providers/happywan.py` 对照。H1.1 已有两个文生用例，其余组合与独立账单待验。

| 用例 | 接口规则 | 参考差异与待测项 |
| --- | --- | --- |
| H1.1 文生 | `reference_task_type=auto`，无素材时须提供提示词 | 首测 480P、2 秒、16:9、静音、MP4。 |
| H1.2 首帧、尾帧、首尾帧 | auto，first_frame 与 last_frame 各最多一张，不能混普通参考 | 三种模式分别测，核实首尾顺序与输出帧。 |
| H1.3 综合参考 | reference，按 `input.media` 数组顺序分别编号 reference_image、reference_video、reference_audio。最多 50 图、10 视频、10 音频，共 70 件 | 验证只传音频、混用、同素材多角色与指令中引用序号。 |
| H1.4 编辑 | edit，比例 adaptive，时长 -1，输出可能非整秒，约短 0.2 秒 | 参考要求 edit_source，提示词指定视频 1。首轮限一个明确源并冻结排序，复核原音和实际时长。 |
| H1.5 延长 | extend，比例 adaptive，仅 reference_video。单向输出新增段，双向输出完整段，duration 分别指新增时长和总时长 | 参考只收一个 extend_source，方向用提示词表达。分别核实向前、向后、双向及收费区间。 |
| H1.6 文本 | 提示词与媒体至少有一项，提示词至多 25000 字符，上游超长会截断 | 参考在编辑、延长时追加指令。对最终文本计数，超限拒绝。测空白、中英文、特殊字符、字节和 token 差异。 |
| H1.7 输出 | 480P、720P、1080P（默认），比例默认 adaptive 或 21:9、16:9、4:3、1:1、3:4、9:16。时长默认 -1 或整数 2 至 45 秒 | 参考把小写分辨率转大写，需拒绝小数、布尔时长和裁剪。标准版不开放 4K、HDR。 |
| H1.8 声音与容器 | `audio` 默认 true，false 表示无音轨。MP4 默认，另有 MOV，默认 24 fps | 参考传 generate_audio 对应的 audio，默认关闭水印。验证静音与有声、封装、帧数、水印。保留原声需另证。 |
| H1.9 来源 | 图、音支持 URL 或 Base64，视频用 URL。支持临时 OSS 地址 | 首轮仅受控 HTTPS，验归属、签名寿命、重定向、拉取失败、过期、域名与账号隔离。临时上传另验。 |

| 素材 | 官方边界 | 待复核 |
| --- | --- | --- |
| 图 | JPEG、PNG、BMP、WebP、HEIC、HEIF、TIFF、GIF，单边 240 至 8000，长短边比至多 8，单张 30 MB | 透明通道和动图首帧、实际解码、MIME 限制。 |
| 视频 | MP4、MOV，H.264 或 H.265，音轨 AAC、MP3，MOV 另可 PCM。单边 240 至 4096，长短边比至多 8，24 至 60 fps，VFR 按平均，单件 200 MB。单段 2 至 45 秒，视频合计至多 45 秒 | 实测帧率、多个输入时长求和与生成后回用。 |
| 音频 | WAV、MP3，单件 15 MB，单段 2 至 45 秒，音频合计至多 45 秒 | 采样率、声道、真实编码与长尾误差。 |

参考按 MiB 校验，须区分官方 MB 与实际字节。三类累计字节、解码资源预算独立验收。按[模型探测清单](../../docs/checklists/model-probing.md)逐边界验证上下限及内外一步、缺省与显式零、非法类型、枚举大小写、互斥组合与最终实际输出。

## 成本与恢复矩阵

[北京刊例](https://help.aliyun.com/zh/model-studio/model-pricing)按输出分辨率计算输入视频与输出视频的秒数之和，480P、720P、1080P 每秒分别 0.30、0.60、1.20 元，声音开关同价，请求失败不计费。以合同和实际账单核验非整秒、取消、超时与网关加价。自适应时长须有可确认费用上限。平台积分报价、冻结、交付核销、供应商用量、实际成本分开留证。

以下为待注入断言。复用媒体队列与账本，调用前持久化授权修订、账号与路线版本、输入摘要、请求身份和冻结凭据。事务外执行。每阶段设置连接、读取、总时限与次数预算，缺预算不得启用。

| 边界与故障 | 原身份与允许动作 | 用户结果 |
| --- | --- | --- |
| 签名或上传时中断 | 先核实素材，再按原账号、版本和摘要复用。上传结果未知不重传，保存原资产身份。受控 HTTPS 无激活阶段 | 说明素材不可访问或待核查，未发生成则解冻。 |
| 提交超时、失租、429/5xx、响应冲突 | 每次确认最多一次提交。保存 `output.task_id`，`request_id` 仅追踪。未证明上游幂等或无号精确查询。明确拒绝保留原码，未知不重发，有号查原任务 | 区分明确拒绝解冻和受理待核查。 |
| 断线、发布重启、轮询失败 | 任务号查询有效期 24 小时。原账号有界退避 GET，PENDING、RUNNING 继续，FAILED、CANCELED 记录终态。UNKNOWN、过期和身份冲突保留待核查，旧租约只补事实 | 重连显示持久阶段与积分状态。明确未交付解冻。 |
| 用户取消与开始执行并发 | [通用取消](https://help.aliyun.com/zh/model-studio/manage-asynchronous-tasks)只支持 PENDING 时 POST 同域 `/api/v1/tasks/{task_id}/cancel`。具体模型及网关未验，关闭远端取消。启用后最多调用一次，超时或 UnsupportedOperation 只查原任务 | 停后续，告知在途无法取消或待确认。成功交付由用户承担。 |
| SUCCEEDED 后下载失联、归档回滚、重复交付 | 及时持久化受保护的结果定位，按链接过期时间限量下载、解码并去重归档。只恢复原结果，禁止重生。交付与解冻竞态须互斥 | 可验证交付核销一次。截止仍未交付解冻，平台承担，迟到不得补扣。供应商未知成本继续核查。 |

## 取证和上线缺口

- WAN-O1 在参考仓库运行 `PYTHONPATH=src .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_media_catalog.py -k happywan`，19 通过、44 未选。禁用缓存产生一条 cache_dir 配置警告。WAN-R1 为该仓库 `docs/development/media-generation.md` 列出的真实编辑、首尾帧及混合参考发布用例。未取得本项目回执、产物与账单，不作为启用证据。
- 补验原码透传、实际值和阈值、鉴权、限流、审核、回执乱序、重启接管和取消。记录脱敏排查号、阶段耗时、调用数、实际工具路径、文件测量、积分去向与清理。
- 本次无 SQL、服务、配置变动。按[接入清单](../../docs/checklists/provider-integration.md)验证共享账号及路线限额，提交、轮询、下载分开限流，所有实例同配置向下均分，零份额停领，占用只释放一次。十万用户到达下分批准入与积压消退尚未验证。按[部署清单](../../docs/checklists/deployment.md)复测无 CLI 环境、用户切换、旧单回收、禁用和回滚不补发。


## 网关真机证据

2026-12-22，授权测试代号 ali-wan。HTTPX 直调参考工作空间，X-DashScope-Async 启用。按[探测约定](README.md)串行两例，单例一次创建、最多 65 次原身份查询、一次下载、600 秒。仅文生 480P，16:9，auto，静音，MP4，关闭水印。错误结束，不重提。

- **H1-T1** 申请 2 秒。POST HTTP 200，0.26 秒取得 output.task_id。原单 GET 14 次，RUNNING 后 SUCCEEDED。单次下载，86.61 秒完成。ffprobe 与 FFmpeg 全片解码，首帧可见陶壶静物。无音轨，H.264，854×480，24 fps，49 帧，2.041667 秒，543726 字节，SHA-256 前缀 31c7af4563de。usage.duration=2，保留精确实长，不向用户自动多计一秒。实际账单未取得。
- **H1-N1** 只将时长改为 1 秒。POST HTTP 200，0.28 秒取得任务号。首次查询 HTTP 200，6.43 秒取得 FAILED。output.code 为 InvalidParameter，output.message 明确 duration 必须为 -1 或 2 至 45 的整数，符合[公开限制](https://help.aliyun.com/zh/model-studio/happywan-video-generation-api-reference)。无产物，费用待核查。应保留已受理事实、下游原码和时长提示，明确失败后解冻。
- 私有探测脚本的通用顶层错误提取没有捕获嵌套原码，终态检查中止。重读同一次私有查询回执核实上述业务码，未重发。正式适配器须同时检查顶层与 output、验证原任务身份，并测试错误码缺失或冲突。
