# GPT Image 2 兼容网关探测 G1

2026-12-22，基线 `cf4bc78`，授权测试身份代号 ai-image-gateway。**needs_review，未开放**。按 ai-tool @ `3f1e00de2e` 的 common/config.py 中 OpenAIImageConfig 和 common/image/providers/openai_image.py 指向的内部代理验证。OPENAI_IMAGE_API_KEY 与生成、编辑两个 URL 同属原绑定。禁止把代理凭据发往公开站点。

## 接口和边界

- [模型页](https://developers.openai.com/api/docs/models/gpt-image-2)和[生成接口](https://developers.openai.com/api/reference/resources/images/methods/generate)适用于公开服务。官方已标记 gpt-image-2 弃用，计划 2027-02-10 关闭。内部映射和下线时间须单独核实，迁移到 2.5 或 2.6 必须重新探测、报价与确认。
- G1-T 无参考时 POST /v1/images/generations，JSON 明确 model、prompt、size、quality、n、output_format。按[生成参数](https://developers.openai.com/api/reference/resources/images/methods/generate)验证提示词空值、全空白、中英文字符、字节与 32000 字符前后一步。PNG 省略仅适用于 JPEG/WebP 的 output_compression。暂不支持流、透明、自动尺寸或多产物。
- G1-E 按[编辑接口](https://developers.openai.com/api/reference/resources/images/methods/edit)验证 POST /v1/images/edits。实测 multipart，按顺序重复 image[] 字段。先核实所有引用的所有权、版本、类型、解码、像素和总字节。任一下载失败都在提交前阻断，禁止少图提交或回退文生。参考实现 _call_edits 会跳过失败的素材，全部失败时改文生，不能复用此逻辑。
- ai-tool 的 common/image/models.py 声明最多 16 张参考和 4 张输出，但其单次生成实现请求一张。后续测 0、1、2、15、16、17 张参考，核对角色顺序、格式、透明通道和累计字节。多张输出须验证返回数组、不足、部分失败及逐件价格，禁止只取首张后按全部收费。参考默认 1K、medium，[本项目旧设置](../../shared/generation_profiles.py)为 2K、high。计划与执行必须显式一致，非法质量或画幅禁止回退默认值。
- [公开尺寸限制](https://developers.openai.com/api/reference/resources/images/methods/generate)为两边各是 16 的倍数、最大边 3840、长短边比不超过 3、总像素 655360 至 8294400。[离线检查](../../tests/check_reference_media_catalog.py)对照参考 _SIZE_MAP 的 1K、2K、4K 三档与 1:1、2:1、4:3、3:4、16:9、9:16、21:9、9:21 八个比例。24 组均满足算术限制，不能据此开放全部组合。

## G1 真机记录

测试使用私有脚本的 HTTPX 直调路径，关闭继承代理、重定向和重试。每例先持久化意图和输入摘要，一次 POST、n=1、quality=low、PNG。前三个批次分别限制 1、2、3 次，串行，每例限时 600 秒，单次读取超时 240 秒，响应最多 24000000 字节。失败或未知停提，未产生新增重试。用自制茶壶静物，成功均校验单个 data[].b64_json、严格解码、ffprobe 测量、FFmpeg 全量解码及目检。摘要为 SHA-256 前 12 位。tokens 为回执输入与输出，实际账单未取得。

| 证据 | 模式与申请尺寸 | HTTP 及实际规格 | tokens | 字节与摘要 | 提交至核验 |
| --- | --- | --- | --- | --- | --- |
| G1.1 | T 1024×1024 | 200 同尺寸 PNG | 31 + 196 | 1316572 / e7b2901051d2 | 13.56 秒 |
| G1.2 | E 1024×1024，输入 G1.1 原文件 | 200 同尺寸 PNG，陶壶变绿，构图与蓝色背景保留 | 1043 + 196 | 1319892 / 6dbb74388a12 | 22.87 秒 |
| G1.3 | T 1344×576 | 200 同尺寸 PNG，21:9 | 31 + 78 | 984835 / 53b117f0309d | 13.60 秒 |
| G1.4 | T 1024×640 | 200 同尺寸 PNG，达到像素下限 | 31 + 107 | 775711 / 3f436f56efe0 | 13.63 秒 |
| G1.5 | T 3840×2160 | 200 同尺寸 PNG，达到最大边与像素上限 | 31 + 371 | 5828550 / 6f510f8909d8 | 23.10 秒 |
| G1.6 | T 1024×624，低于下限 | 429 RateLimitReached，建议等待 33 秒，停止测试 | 未知 | 无产物，尺寸拒绝行为未验证 | 2.35 秒收到回执 |

G1.6 后停止该批，未重发。超过建议等待时间且冷却超过 120 秒后，另立一次竖屏边界探测 **G1.7**。640×1008，其他参数同 G1.4，1.19 秒返回 HTTP 400 invalid_value，明确说明低于最小像素数，无产物。该结果与 G1.4 一起支持公开下限，不能改写 G1.6 的原始限流事实。

## 恢复与费用

- 两接口为同步返回。尚无已证实的幂等、异步查询或取消。提交前失租停止，可能已发出后断线记 unknown，不重提。已在途无法取消时提示用户，保留读取和原结果回收。保存受保护的同步结果、调用身份与用量后再处理。禁止记录原报文、提示词、认证头和 base64。
- HTTP 429 单列限流，保留原码、等待建议和排查编号，不能据此推导参数无效或费用为零。验证响应缺失、损坏、尺寸不符、写入中断、下架和迟到成功。有效交付才核销，未交付按[冻结截止](../../docs/standards/14-credit-settlement.md#取消与冻结上限)收敛。
- 公开 token 刊例、代理账单与平台按张定价分别核查。补验 medium、high、提示词、低于最小尺寸、图片组合、输出数量、计费与网关版本。在[发布检查](README.md)全部完成前禁止启用。

### 图片模型回执核验

12 月 23 日按 ai-tool 的 OpenAIImageProvider 文生图请求独立探测。网关成功回执可省略 model，也可能返回 gpt-image-2 或[官方快照](https://developers.openai.com/api/docs/models/gpt-image-2) gpt-image-2-2026-04-21。仅此路线允许上述精确标识，禁止按前缀猜测其他版本。出站仍使用批准的 gpt-image-2，价格、授权和图片检查不变。矛盾身份仍保留原单，不核销、不重发。不追认已经丢失原始交付凭据的历史回执。
