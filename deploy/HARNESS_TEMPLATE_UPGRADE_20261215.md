# 沙箱模板升级（2026-12-15）

## 范围与配置

来源：ali 项目 `1beef58` 的 `deploy/ali/provider-releases.json`，使用恢复存储客户端和 FUSE 的最终模板。

| 配置 | 原模板 | 新模板 | 内置 Harness |
| --- | --- | --- | --- |
| XIAOBAI_MEDIA_TEMPLATE_CLAUDE | ka8hxgwq95vppicyuxxa | bpxcvazul3owafcawpao | Claude Code 2.1.346 |
| XIAOBAI_MEDIA_TEMPLATE_DEEPSEEK | o0je6v7ptl5vp6e5psc8 | cpo1idpi1xg21ji0idaj | SDK/runtime 0.2.3a3 |
| XIAOBAI_MEDIA_TEMPLATE_CODEX | 26arbmue706oyki076rk | u8m7pkjki9y1rgwqqv8z | Codex 0.177.4 |
| VIDEO_AGENT_EDIT_SANDBOX_TEMPLATE | auodcr6d3w4y5hiydkpi | cpo1idpi1xg21ji0idaj | 完整 CPU 环境／DeepSeek |

三个专属模板均为 primary-full-cpu，基础模板复用完整环境。Codex 不再被宿主打包的旧二进制覆盖；未配置专属模板时仍使用显式本地 bundle。沙箱 DeepSeek 打包版本同步为 0.2.3a3；宿主导演的 SDK/runtime 和共享进程版本门禁同时升级到 0.2.3a3，发布前必须通过原生共享进程、消息追加、取消与恢复回归。

## 跨服务与容量审查

- 导演／媒体入队：`shared.media.submit` 冻结模板到任务 payload，必须重启所有导演进程加载新配置；API 和媒体实例也统一刷新配置。
- 媒体执行：改变客户端来源、模板和宿主导演 SDK/runtime；仍沿用 job/lease/revision/execution、持久分配意图、未知结果对账、能力令牌、事件、交付校验和清理。
- SQL／Redis：无 DDL、查询或键生命周期变更，无数据迁移。历史 payload 保留原模板身份，不改写历史任务。
- 准入／资源：无阈值、线程池、重试、全局额度或同类型实例配置差异。模板升级不构成十万用户并发认证；回归验证队列／租约／重复请求及资源释放，每种 Harness 的云端用例串行进行，最多两条独立验收链同时运行。
- 原执行中任务继续绑定原沙箱；未终态任务、未退休分配或其他项目还引用旧模板时，不得删除旧模板。

## 发布与回退

预估适配和本地验证约 40–60 分钟；三条真实模型交付验证另需约 10–30 分钟，以实际云端耗时为准。新增 Claude/Codex 两条真实上传验收和三种 Harness 各一条真实视频剪辑 Case，复用 DeepSeek 上传用例；覆盖模板冻结、模型工具调用、逐字节下载、逐像素透明裁切、视频截取重排／缩放／叠加／音频及资源回收。

1. 核对任务、租约、provider 未决请求及 sandbox cleanup；备份全部正式配置与代码，运行 Nginx 检查。
2. 先验证目标镜像版本和依赖，通过后提交推送；用 `scripts/sync_local_deployment.py` 同步确切版本。
3. 原子更新四个模板配置，所有同角色实例共用一份配置；重启实际受影响的 API、导演和媒体实例，验证实际进程环境。
4. 先跑三种 Harness 的目标真实上传交付测试，再执行回归集合；未授权的无关付费生成仍跳过，不算通过。
5. 回退时恢复备份配置和上一代码，统一重启相同服务；已有任务仍按原 payload/沙箱身份回收。旧模板删除后不再使用指向它们的配置回退。

## 验证证据

发布前：三种真实云模板的版本、FUSE 和媒体 Python 依赖已验证，测试沙箱均确认删除；新版 SDK 的 255 条单元测试、原生共享进程与三条追加消息测试、规范链接检查通过。受影响的 140 条隔离队列／SQL／故障用例最终全部通过（包含 10 万行隔离数据基准，不代表十万用户并发认证）。`90031ad` 已通过 GitHub 官方 Git Data API 发布到 main，返回 commit/tree 与本地完全相同；六个受影响服务已重启，实际配置一致，宿主 SDK/runtime 均为 0.2.3a3。发布后真实交付结果继续写入本节。初轮临时解释器被 CLI Landlock 拒绝、加载正式素材配置导致夹具未绑定版本，均作为测试环境失败保留；未放宽生产隔离，改用完整隔离 venv 和匹配测试的环境后复测。私有原始记录位于部署目录 `.data/releases/harness-20261215/`，不提交凭证、用户数据或原始日志。


首轮 Claude 真实图片任务失败：`python -I` 忽略任务 helper 路径，随后触发永久上下文预算拒绝并被原生客户端持续重试。视频任务也出现隔离模式导入错误，须以最终产物验收为准。适配补充：说明普通 Python 调用与隔离模式显式 helper 路径；恢复 Claude 默认提示缓存（[官方说明](https://code.claude.com/docs/en/model-config#prompt-caching-configuration)）；桥接仅将明确的永久预算 429 转为 400，临时限流仍为 429。预算、准入、SQL/Redis、令牌身份和回执门禁不变，不提高额度掩盖失败。已下发任务保持原脚本，修复仅用于新分配；失败任务终态及回收确认后再创建独立验收任务。

真实视频验收允许导演完成剪辑后发起只读 `video_read` 检查；仍严格要求仅一个 `agent_edit`、全部任务成功、零生成请求、剪辑模板匹配、成片下载与解码校验通过、沙箱退休及唯一完成事件。首轮验收器将正常视频复核误判为第二个剪辑任务，修正为按任务类型校验，不放宽成片断言。

补充复跑：Claude 一条任务成功交付的 48 帧视频已经从归档取回并逐帧验证；另一条同类任务在多次脚本修改后触发原 420 秒时限。补充运行指令要求合并处理与回读验证、按有损编码合理误差校验、已通过检查仅在产物变化或新失败证据时重做并及时提交；用户明确的精确像素/字节要求仍保持。未增加预算或时限。三种离线 fallback 包也同步到 Claude 2.1.346、Codex 0.177.4、DeepSeek 0.2.3a3，并验证归档内二进制哈希与版本。
