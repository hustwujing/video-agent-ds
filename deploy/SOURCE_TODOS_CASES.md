# 源项目迁移的 84 个专项场景

表中每个场景只计一个稳定用例 ID。执行入口、依赖、故障次数和日志策略见 [验收清单](../tests/real_machine_cases.json)。
分组采用原确认方案。10 项云端无 Mock 场景已计入总数。每项还须检查原始证据、用户可见结果、实际工具调用和清理情况。
证据列记录相应版本通过的私有验收批次，不能推断最新提交或线上已通过。待验不计成功。

| 序号 | 验收重点 | 稳定 ID | 测试入口 | 证据批次 |
| --- | --- | --- | --- | --- |
| 01 | 编剧生命周期 · 纯剧本 | `RM-V6-LIVE-WRITER-001` | `live_v6_writer` | online-writer1，91ea923 |
| 02 | 编剧生命周期 · 局部改稿 | `RM-V6-LIVE-WRITER_REVISION-001` | `live_v6_writer_revision` | online-revision1，91ea923 |
| 03 | 编剧生命周期 · 转拍摄并进入分镜 | `RM-V6-LIVE-WRITER_STORYBOARD-001` | `live_v6_writer_storyboard` | online-board1 失败，修复后 online-board2 通过，379d9c8 |
| 04 | 编剧生命周期 · 预算和事件失败一起回滚 | `RM-TODOS-WRITER-LIFECYCLE-001` | `test_budget_and_event_failure_rollback_task_and_operation` | todos-stage10 |
| 05 | 编剧生命周期 · 取消、过期及跨会话拒绝 | `RM-TODOS-WRITER-LIFECYCLE-002` | `test_cancel_expiry_and_cross_conversation_never_reserve` | todos-stage10 |
| 06 | 编剧生命周期 · 澄清和并发答复 | `RM-TODOS-WRITER-LIFECYCLE-003` | `test_concurrent_answers_cas_and_clarification_has_no_artifact_version` | todos-stage10 |
| 07 | 编剧生命周期 · 冻结设置与并发准备 | `RM-TODOS-WRITER-LIFECYCLE-004` | `test_frozen_settings_survive_configuration_change_and_new_prepare_race` | todos-stage10 |
| 08 | 编剧生命周期 · 迟到结果绑定原稿 | `RM-TODOS-WRITER-LIFECYCLE-005` | `test_late_result_requires_current_parent_and_exact_original_version` | todos-stage10 |
| 09 | 编剧生命周期 · 本地修改不再调用模型 | `RM-TODOS-WRITER-LIFECYCLE-006` | `test_local_edit_consumes_no_model_budget_and_invalid_publish_rolls_back` | todos-stage10 |
| 10 | 编剧生命周期 · 接管保留检查点和已完成事实 | `RM-TODOS-WRITER-LIFECYCLE-007` | `test_takeover_keeps_checkpoint_and_global_model_completed_fact` | todos-stage10 |
| 11 | 编剧生命周期 · 重复立项只受理一次 | `RM-TODOS-WRITER-LIFECYCLE-008` | `test_two_connections_accept_identical_create_once` | todos-stage10 |
| 12 | 编剧生命周期 · 未知结果阻止再发 | `RM-TODOS-WRITER-LIFECYCLE-009` | `test_unknown_blocks_new_revision_and_late_failure_cannot_weaken_fact` | todos-stage10 |
| 13 | 编剧生命周期 · 无效模型结果保留原错误 | `RM-TODOS-WRITER-TOOLS-003` | `test_invalid_completed_response_retains_original_error_without_replay` | todos-stage10 |
| 14 | 编剧生命周期 · 容量拒绝未发送 | `RM-TODOS-WRITER-TOOLS-004` | `test_model_capacity_rejection_records_no_send_and_no_automatic_retry` | todos-stage10 |
| 15 | 编剧生命周期 · 存储失败恢复原回复 | `RM-TODOS-WRITER-TOOLS-005` | `test_storage_failure_recovers_original_response_in_same_tool_without_second_model` | todos-stage10 |
| 16 | 编剧生命周期 · 增删台词及更换说话人 | `RM-TODOS-WRITER-CONSENT-006` | `test_structural_edit_receipt_and_real_host_continuation_preserve_original` | todos-stage10 |
| 17 | 确认、分镜和拍摄交接 · 创作确认继承与修改失效 | `RM-TODOS-HANDOFF-001` | `test_exact_handoff_inherits_only_creative_consent_and_edits_invalidate` | todos-stage10 |
| 18 | 确认、分镜和拍摄交接 · 新增画面要求复核 | `RM-TODOS-HANDOFF-002` | `test_new_visual_content_requires_review` | todos-stage10 |
| 19 | 确认、分镜和拍摄交接 · 拦截分镜后的原稿变化 | `RM-TODOS-HANDOFF-003` | `test_source_revision_change_between_storyboard_and_plan_is_rejected` | todos-stage10 |
| 20 | 确认、分镜和拍摄交接 · 未确认或继承开关关闭 | `RM-TODOS-HANDOFF-004` | `test_unconfirmed_or_disabled_cannot_inherit` | todos-stage10 |
| 21 | 确认、分镜和拍摄交接 · 重复确认与付费授权隔离 | `RM-TODOS-WRITER-CONSENT-001` | `test_confirm_is_exact_idempotent_owner_bound_and_never_paid_authorization` | todos-stage10 |
| 22 | 确认、分镜和拍摄交接 · 旧确认卡不能覆盖新稿 | `RM-TODOS-WRITER-CONSENT-005` | `test_new_draft_rejects_stale_card_and_clears_old_confirmation` | todos-stage10 |
| 23 | 确认、分镜和拍摄交接 · 提交时核对新台词与静默镜头 | `RM-TODOS-HANDOFF-005` | `test_revised_script_checks_actual_submission_and_silent_shot` | todos-stage10 |
| 24 | 确认、分镜和拍摄交接 · 混编保留原稿与对白 | `RM-TODOS-HANDOFF-006` | `test_blend_keeps_script_origin_and_dialogue_without_inheriting_segment_consent` | todos-stage10 |
| 25 | 确认、分镜和拍摄交接 · 角色确认与定妆图 | `RM-V6-LIVE-DESIGN-001` | `live_v6_design` | paid-design4 过程失败，paid-design5 在 ec5ebff 复验通过，见 R80、R94 |
| 26 | 确认、分镜和拍摄交接 · 用定妆图拍摄 V7 | `RM-V6-LIVE-DESIGN_VIDEO-001` | `live_v6_design_video` | paid-design_video1，4911043 |
| 27 | 确认、分镜和拍摄交接 · 合片和交付 | `RM-V6-LIVE-DELIVERY-001` | `live_v6_delivery` | paid-delivery1 失败，修复后 paid-delivery2 通过，3c3196b |
| 28 | 确认、分镜和拍摄交接 · 执行中重启恢复原任务 | `RM-V6-LIVE-RECOVERY-001` | `live_v6_recovery` | paid-recovery1，3c3196b |
| 29 | 视频解析 · 原片分析 | `RM-V6-LIVE-ANALYSIS-001` | `live_v6_analysis` | online-analysis1 失败，修复后 online-analysis2 通过，469e335 |
| 30 | 视频解析 · 基于原报告追问 | `RM-V6-LIVE-ANALYSIS_QUERY-001` | `live_v6_analysis_query` | online-query1，469e335 |
| 31 | 视频解析 · 指定时窗精查 | `RM-V6-LIVE-ANALYSIS_REFINE-001` | `live_v6_analysis_refine` | online-refine1，469e335 |
| 32 | 视频解析 · 只恢复原归档任务 | `RM-TODOS-ANALYSIS-LIFECYCLE-002` | `test_archive_recovery_is_original_running_job_and_cannot_create_model_calls` | todos-stage10 |
| 33 | 视频解析 · 取消后保留旧结果 | `RM-TODOS-ANALYSIS-LIFECYCLE-003` | `test_cancel_retains_original_artifact_without_advancing_task` | todos-stage10 |
| 34 | 视频解析 · 并发提交与原回复复用 | `RM-TODOS-ANALYSIS-LIFECYCLE-004` | `test_concurrent_original_step_submits_once_and_recovery_reuses_response` | todos-stage10 |
| 35 | 视频解析 · 锁定原片与每版报告 | `RM-TODOS-ANALYSIS-LIFECYCLE-005` | `test_create_query_refine_freeze_source_and_keep_every_revision` | todos-stage10 |
| 36 | 视频解析 · 缺原件不得完成 | `RM-TODOS-ANALYSIS-LIFECYCLE-006` | `test_missing_archival_cannot_publish_completed` | todos-stage10 |
| 37 | 视频解析 · 结果未知时禁止换步骤重发 | `RM-TODOS-ANALYSIS-LIFECYCLE-009` | `test_unknown_blocks_changed_step_and_new_operation` | todos-stage10 |
| 38 | 视频解析 · 元数据来源须补原片 | `RM-TODOS-ANALYSIS-WORKER-001` | `test_actual_cli_metadata_only_source_returns_persisted_input_required` | todos-stage10 |
| 39 | 视频解析 · 取消与迟到上传准备 | `RM-TODOS-ANALYSIS-WORKER-004` | `test_missing_media_cancel_and_late_preparation_do_not_publish_as_completed` | todos-stage10 |
| 40 | 视频解析 · 重启只使用原字节 | `RM-TODOS-ANALYSIS-WORKER-007` | `test_restart_restores_frozen_bytes_without_reading_new_asset_or_external_source` | todos-stage10 |
| 41 | 模型与 Profile · 账号权限和显式管理员 | `RM-TODOS-SETTINGS-007` | `test_owner_boundaries_and_explicit_global_admin` | todos-stage10 |
| 42 | 模型与 Profile · 并发版本只能一个胜出 | `RM-TODOS-SETTINGS-010` | `test_two_connections_cas_only_one_winner` | todos-stage10 |
| 43 | 模型与 Profile · 全局策略和提示词版本 | `RM-TODOS-SETTINGS-API-001` | `test_admin_policy_cas_global_prompt_and_frozen_selection` | todos-stage10 |
| 44 | 模型与 Profile · 内置配置隔离与只读 | `RM-TODOS-SETTINGS-API-004` | `test_builtin_selection_is_exact_owner_scoped_and_read_only` | todos-stage10 |
| 45 | 模型与 Profile · 冻结快照篡改或缺失 | `RM-TODOS-GENERATION-SETTINGS-001` | `test_mutated_frozen_settings_and_missing_model_never_reach_provider` | todos-stage10 |
| 46 | 模型与 Profile · 下架模型仅核对原任务 | `RM-TODOS-GENERATION-SETTINGS-002` | `test_removed_model_blocks_fresh_call_but_original_receipt_is_still_read` | todos-stage10 |
| 47 | 模型与 Profile · 更新设置使付费批准失效 | `RM-TODOS-GENERATION-TOOLS-001` | `test_explicit_refresh_changes_scope_and_invalidates_original_paid_authorization` | todos-stage10 |
| 48 | 模型与 Profile · 编译与重启沿用原选择 | `RM-TODOS-GENERATION-TOOLS-002` | `test_selection_reaches_compiler_and_restart_without_rewriting_existing_plan` | todos-stage10 |
| 49 | 检索与索引 · 实际语料与源召回比较 | `RM-TODOS-INDEX-007` | `test_published_corpus_quality_through_real_shared_search` | index-proof4 |
| 50 | 检索与索引 · 语义相关性及旧编码器复用 | `RM-TODOS-INDEX-009` | `test_semantic_recall_relevance_gate_and_exact_encoder_survive_incremental_changes` | index-proof4 |
| 51 | 检索与索引 · 增删改、重建同名素材及旧写迟到 | `RM-TODOS-INDEX-001` | `test_add_modify_delete_recreate_and_late_old_writes` | index-proof4 |
| 52 | 检索与索引 · 有界分批和共享游标 | `RM-TODOS-INDEX-002` | `test_bounded_batches_persist_shared_cursor_and_only_confirm_complete_revision` | index-proof4 |
| 53 | 检索与索引 · 未知写入后接管 | `RM-TODOS-INDEX-003` | `test_cursor_not_advanced_on_unknown_write_and_takeover_replays_idempotently` | index-proof4 |
| 54 | 检索与索引 · 全量前位置、切换、追平与旧索引释放 | `RM-TODOS-INDEX-004` | `test_full_snapshot_position_switch_then_catch_up_and_release_old` | index-proof5 |
| 55 | 检索与索引 · 远程写后丢租约 | `RM-TODOS-INDEX-005` | `test_lease_loss_after_remote_write_cannot_advance_shared_cursor` | index-proof4 |
| 56 | 检索与索引 · 七天调度与普通变更 | `RM-TODOS-INDEX-010` | `test_weekly_schedule_does_not_rebuild_for_an_ordinary_release` | index-proof4 |
| 57 | 界面与流式进度 · 子任务历史和修订 | `RM-TODOS-BROWSER-001` | `child_progress_revision_history` | todos-stage10 |
| 58 | 界面与流式进度 · 账号预设和草稿 | `RM-TODOS-BROWSER-002` | `agent_settings_builtin_drafts` | todos-stage10 |
| 59 | 界面与流式进度 · 图片设置及重新报价 | `RM-TODOS-BROWSER-003` | `image_settings_original_request_and_requote` | todos-stage10 |
| 60 | 界面与流式进度 · 原 Take 输入 | `RM-TODOS-BROWSER-004` | `take_history_original_inputs` | todos-stage10 |
| 61 | 界面与流式进度 · 视频设置及重新报价 | `RM-TODOS-BROWSER-005` | `video_settings_original_request_and_requote` | todos-stage10 |
| 62 | 界面与流式进度 · 合并高频进度并限量 | `RM-TODOS-CHILD-PROGRESS-002` | `test_flood_is_coalesced_and_step_event_cap_is_enforced` | todos-stage10 |
| 63 | 界面与流式进度 · 分片字节与单次完成 | `RM-TODOS-STREAM-SOCKET-003` | `test_real_stream_split_bytes_finishes_once_without_private_reasoning` | todos-stage10 |
| 64 | 界面与流式进度 · 断线或取消保留未知 | `RM-TODOS-STREAM-SOCKET-005` | `test_truncated_eof_and_cancel_keep_original_unknown` | todos-stage10 |
| 65 | 数据迁移与恢复 · 停写备份恢复与重演 | `RM-TODOS-MIGRATION-012` | `test_full_offline_migration_backup_replay_and_rerun_keep_original_requests` | todos-stage10 |
| 66 | 数据迁移与恢复 · 历史授权索引保留 | `RM-TODOS-MIGRATION-003` | `test_exact_legacy_approval_index_upgrade_preserves_rows_and_repeats` | todos-stage10 |
| 67 | 数据迁移与恢复 · 素材与公共游标保留 | `RM-TODOS-MIGRATION-007` | `test_old_material_build_receipts_and_shared_cursors_survive_encoder_column` | todos-stage10 |
| 68 | 数据迁移与恢复 · 未知旧结构拒绝漂移 | `RM-TODOS-MIGRATION-008` | `test_old_storyboard_unknown_drift_blocks_all_persistent_changes` | todos-stage10 |
| 69 | 数据迁移与恢复 · 脚本原回执与设置保留 | `RM-TODOS-MIGRATION-009` | `test_rerun_keeps_original_writer_receipts_and_settings` | todos-stage10 |
| 70 | 数据迁移与恢复 · 有在途任务时不得擅自转换 | `RM-TODOS-WORKSPACE-CONVERSION-005` | `test_started_legacy_job_blocks_before_any_queued_conversion` | todos-stage10 |
| 71 | 配置开关与受控并行 · 模型与个人提示词开关和幂等回执 | `RM-TODOS-SETTINGS-003` | `test_exact_receipts_survive_flags_and_reject_changed_payload` | todos-stage10 |
| 72 | 配置开关与受控并行 · 关闭个人预设后的冷恢复 | `RM-TODOS-WRITER-TOOLS-001` | `test_builtin_profile_reaches_real_cli_and_cold_restore_keeps_original_input` | todos-stage10 |
| 73 | 配置开关与受控并行 · 关闭编剧后原任务读取 | `RM-TODOS-WRITER-TOOLS-002` | `test_create_replay_edit_and_read_original_with_single_model_request` | todos-stage10 |
| 74 | 配置开关与受控并行 · 刷新中设置变动拦截 | `RM-TODOS-GENERATION-TOOLS-003` | `test_settings_change_during_refresh_prevents_publication` | todos-stage10 |
| 75 | 配置开关与受控并行 · 独立取消和过期租约 | `RM-TODOS-WORKSPACE-001` | `test_cancel_and_stale_lease_cannot_affect_sibling_result` | todos-stage10 |
| 76 | 配置开关与受控并行 · 冲突时不覆盖工作区 | `RM-TODOS-WORKSPACE-002` | `test_conflict_retains_original_result_and_manifest_without_overwriting_peer` | todos-stage10 |
| 77 | 配置开关与受控并行 · 导演同批只允许指定任务对 | `RM-TODOS-WORKSPACE-005` | `test_director_same_batch_pair_keeps_original_yield_and_blocks_third` | todos-stage10 |
| 78 | 配置开关与受控并行 · 并发重复提交 | `RM-TODOS-WORKSPACE-006` | `test_duplicate_analysis_and_discovery_never_reset_active_candidate` | todos-stage10 |
| 79 | 配置开关与受控并行 · 投影失败时计数与回执同步回滚 | `RM-TODOS-WORKSPACE-007` | `test_projection_failure_rolls_back_job_queue_workspace_and_receipt` | todos-stage10 |
| 80 | 配置开关与受控并行 · 第三项、同类和越权参数拒绝 | `RM-TODOS-WORKSPACE-008` | `test_third_same_kind_disabled_and_host_field_injection_are_rejected` | todos-stage10 |
| 81 | 配置开关与受控并行 · 两个 Worker 合并与分别释放 | `RM-TODOS-WORKSPACE-009` | `test_two_worker_completions_merge_and_release_each_original_queue_slot` | todos-stage10 |
| 82 | 配置开关与受控并行 · 未知请求沿用原输入 | `RM-TODOS-STORYBOARD-CONVERSION-004` | `test_unknown_request_uses_original_input_and_preserves_uncertainty` | todos-stage10 |
| 83 | 容量与资源 · 十万不同 HTTP 用户到达与资源交接 | `RM-ULTIMATE-100K-001` | `ultimate_100k_arrival_turnover` | pressure-candidate5，后续 pressure-candidate9 见容量报告 |
| 84 | 容量与资源 · 混合流量、取消、跨 API 续读和进程替换 | `RM-TODOS-MIXED-CAPACITY-001` | `mixed_activity_stream_cancel_exit_turnover` | mixed4 |

## 补充证据与计数边界

编剧开关见 73，模型覆盖和个人预设见 71–72，创作确认继承见 20。任何配置都不能开启隐式付费或绕过原任务核对。
Unicode 分段和静默结尾还需结合 test_script_handoff，实际台词提交见 23。定妆图开始顺序、部分失败、旧图返修和取消还需结合调度专项。
素材分页、空查询、目录详情与超大载荷由附加检索用例覆盖，详见[检索报告](SOURCE_TODOS_SEARCH.md)。
手机窄屏、慢消费者、事件续读和全部前端交互需要额外浏览器及传输用例，本表的组件测试不能单独证明线上可用。
十万到达与 18 人混合活动分开报告，见[容量报告](SOURCE_TODOS_CAPACITY.md)。
原用例及历史未通过项仍须纳入全量真机测试。任何选择器没有执行、证据不完整或日志无法归属时，都不得把该项作为已通过。

## 上轮未通过用例复查

保留 RM-USER-SIMPLE-001 原始失败。针对 simple_help，在原用户入口指定独立输出
及四类 --process-log 参数，逐个绑定 api、dsh、media、gateway 的日志文件，
外层 runner 同序采集路径。核验服务原始记录、唯一请求、可见答复、无 MCP 调用、
无媒体任务、无活动方案和账号回收。只收到可见答复或缺少日志均不能通过。
该项属于历史复验，不纳入上方 84 项计数。online-help1 已通过，详见[阶段报告](SOURCE_TODOS_PARITY_REVIEW.md)。
