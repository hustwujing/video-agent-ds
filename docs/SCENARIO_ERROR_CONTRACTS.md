# 用户场景错误审计

与 [API 契约](API_RECEIPTS.md) 和 [内部契约](ERROR_CONTRACTS.md) 按操作和事件交叉核对。表中测试为 tests/ 下的入口，待审表示尚未验证完整链路，部分表示仅下文列出的分支有浏览器证据。登记、单测通过均不能代替场景通过。

| 编号 | 操作 | 故障注入 → 预期用户结果 | 测试入口 | 状态 |
|---|---|---|---|---|
| S01 | 登录与恢复 | 过期、撤销、越权 → 区分重新登录与无权限，不泄露他人资源 | check_auth_notice_client.cjs | 待审 |
| S02 | 发送与追加 | 限流、追加超时 → 保留草稿与原请求身份，已受理不重复投递 | check_submission_errors.cjs | 待审 |
| S03 | 导演执行 | 模型断流、工具拒绝、进程退出 → 指明阶段及原请求是否待核对 | check_director_failure_evidence.py | 待审 |
| S04 | 编剧与分镜 | 缺 artifact、身份错配、内容拒绝 → 显示模型回执原因，不归因用户输入 | test_child_error_contract.py | 待审 |
| S05 | 上传 | 任意类型、空文件、容量或存储拒绝 → 标明失败文件与阶段，未知不重传 | check_attachment_upload.cjs | 待审 |
| S06 | 素材馆 | 上传失联、索引异常、搜索坏页、引用失效、删除竞争 → 保留编号，区分无结果 | check_cross_layer_failures.cjs | 部分 |
| S07 | 外部搜索 | B 站或图片来源部分失败 → 区分部分、全失败、零命中 | check_source_research.py | 待审 |
| S08 | 视频解析 | 原片不可用、分析失败、归档缺失 → 区分需补素材与模型异常 | check_video_analysis_worker.py | 待审 |
| S09 | 图片生成 | 并发部分失败、依赖阻断 → 保留成功图，指出阻断项 | check_image_dependencies.py | 待审 |
| S10 | 视频生成 | 队满、额度不足、未知、受理后拒绝 → 展示具体原因与核对建议 | check_cross_layer_failures.cjs | 部分 |
| S11 | 音频生成 | 配音、音乐、音效拒绝或超时 → 区分资源和受理状态 | check_provider_outcomes.py | 待审 |
| S12 | 沙箱剪辑 | 创建、执行、产物发布、清理失败 → 同时展示主因与不同的附加异常 | check_cross_layer_failures.cjs | 部分 |
| S13 | 确认与交互 | 确认后导演失败、拒绝、重复确认、规格错误 → 原卡对应原轮次 | check_cross_layer_failures.cjs | 部分 |
| S14 | 预览与下载 | 失效、损坏、下载中断 → 区分资源与生成失败，保留产物 | check_chat_file_previews.cjs | 待审 |
| S15 | 取消与恢复 | 取消竞争、租约过期、重启、迟到事件 → 终态准确，附带异常仍可见 | check_cross_layer_failures.cjs | 部分 |

## 证据与剩余边界

- S06 验证上传未确认、搜索失败和迟到响应。S10 验证队满、未知和受理后内容拒绝。使用隔离处理器及事件，未调用付费服务。
- S12、S15 在事件入口注入执行失败并伴随发布失败、取消带双错、相同错误去重。S13 注入确认后导演失败，回放带 consumed 状态的确认记录。核对卡片原因、建议、各自编号、取消状态、私有字段不显示、无新增写请求。尚未覆盖真实 SSE 断连、跨页或重新登录。
- 每条分支记录正常对照、故障点、原请求身份、受理与重试事实、持久化结果、事件、实时 DOM、刷新及重新登录后的 DOM。检查无重复付费、无敏感回显、迟到事件不覆盖新状态。隔离注入标明替代层。真机还需过程日志和实际工具路径。
- 新增业务同步更新三份清单。全部分支具备上述证据后才能标为通过。运行 python -m unittest test_scenario_error_contracts 检查登记，浏览器用回环静态站运行 node tests/check_cross_layer_failures.cjs。
