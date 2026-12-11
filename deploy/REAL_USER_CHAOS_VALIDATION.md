# 真实用户行为验证

2026-12-11 在部署环境执行 `tests/run_real_user_chaos_matrix.py`。所有 Case 均从真实 HTTP API 进入，使用实际 DSH Harness、MySQL、Redis、BOSS、Milvus、VLM 和 Worker；没有 `patch/Mock`。最终完整批次使用 4 并发，12/12 通过，耗时 67.209 秒，最大实际并行 suite 为 4。

| Case | 结果 | 耗时（秒） | 验证点 |
| --- | --- | ---: | --- |
| `user_simple_help` | 通过 | 9.272 | 最普通问答，不创建媒体任务 |
| `user_conflicting_requirements` | 通过 | 20.448 | 相互冲突的画幅／执行要求不产生副作用 |
| `user_ambiguous_flip_flop` | 通过 | 30.452 | “继续／算了／换一个／还是刚才”三轮检查点恢复 |
| `user_duplicate_click` | 通过 | 5.272 | 同 request_id 同内容只有一个 turn |
| `user_reused_request_id_conflict` | 通过 | 5.259 | 同 request_id 改内容返回明确 409 |
| `user_rapid_burst_capacity` | 通过 | 6.282 | 快速连发受个人队列上限控制，已受理项正常结束 |
| `user_missing_attachment` | 通过 | 8.273 | 不属于当前对话的附件拒绝，后续对话可恢复 |
| `user_corrupt_video` | 通过 | 13.484 | 真实 BOSS 直传损坏 MP4，Worker 终态 `video_probe_failed`，无内部路径／堆栈外泄 |
| `user_wrong_type_attachment` | 通过 | 7.369 | 文本冒充视频不创建错误媒体任务 |
| `user_cancel_and_resume` | 通过 | 5.288 | 取消轮次后新意图正常执行 |
| `user_complex_plan_only` | 通过 | 25.391 | 手势控舞+胡桃+9:16 创建 V3 方案，0 个付费媒体任务 |
| `user_restart_and_resume` | 通过 | 16.081 | 3 个 DSH Worker 全部重启，checkpoint 恢复并正确记住“珊瑚” |

首次并行执行发现注册集群速率为 2 RPS，4 个并行注册会收到受控 503。验收客户端随后按浏览器契约使用 `Retry-After` 有限重试，不会访问 DB/Redis 查放行状态。损坏视频和错误类型的首次测试误用了旧的原始上传接口，服务正确返回 BOSS 直传 409；Case 改为“申请签名→PUT BOSS→完成回调”后通过。

收尾时测试账号 0、测试对话 0、queued/running turn 0、queued/running media job 0。详细逐 Case JSON 保留在部署机 `.data/real-user-chaos-manifest-final.json`，不提交用户正文、凭证和日志。

另外执行 `live_browser_user_flow`：真实 Chromium 通过 Nginx 登录，同源 API 建立会话，在工作台 composer 发送普通消息，等待实际 DSH 回复，然后携带 `?conversation=` 重新打开页面，500 个可见字符和对话均正常恢复。该 Case 不使用 Playwright `route.fulfill`。
