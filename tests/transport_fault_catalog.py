"""Independent SQL/transport cases and narrow real-runner process-error policy."""

CASES = [
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_input_fetch_timeout_no_intent', '原附件取件超时且未创建意图'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_input_disconnect_no_intent', '原附件读取半途断线且未创建意图'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_input_pool_exhausted_no_intent', '原附件读取池已满且未创建意图'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_input_digest_changed_release', '附件内容摘要变更时释放原冻结'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_input_short_read_release', '附件读取字节不足时释放原冻结'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_image_reference_upload_interrupted', '图片参考上传只读请求前缀即断线'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_submit_truncated_body', '创建响应体提前结束'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_submit_conflicting_framing', '创建响应帧同时声明长度和分块传输'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_submit_body_above_limit', '创建响应声明长度超过读取上限'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_submit_duplicate_json_identity', '创建响应含重复任务号字段'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_submit_invalid_utf8', '创建响应含非法 UTF-8'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_submit_empty_response', '创建响应空正文'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_submit_no_task_identity', '创建响应无任务号'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_task_query_timeout', '原任务查询超时后接管'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_task_query_truncated', '原任务查询短响应后接管'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_task_query_invalid_json', '原任务查询损坏 JSON 后接管'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_task_query_foreign_identity', '原任务查询返回其他任务的终态'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_task_query_unrecognized_state', '原任务查询返回未识别状态'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_task_query_conflicting_terminal', '原任务查询失败与产物冲突'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_download_untrusted_redirect', '下载遇到跳转时拒绝跟随'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_download_expired_ticket', '下载凭据过期返回 403'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_download_socket_timeout', '下载等待响应超时'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_download_premature_eof', '下载正文未完即断开'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_download_declared_oversize', '下载产物声明长度越界'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_download_wrong_mime', '下载返回非媒体内容类型'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_verify_bad_image_container', '图片产物容器损坏'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_verify_wrong_image_dimensions', '图片产物分辨率不符'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_verify_short_video', '视频连续两次时长不足，验证原单接管和退避'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_verify_unexpected_audio_track', '静音视频产物含音轨'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_boss_receipt_put_interrupted', 'BOSS 原回执上传中断'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_boss_receipt_readback_timeout', 'BOSS 原回执上传后回读超时'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_boss_receipt_readback_hash_mismatch', 'BOSS 原回执上传后回读摘要异常'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_boss_restore_interrupted', 'BOSS 恢复原回执时断线'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_boss_restore_corrupt', 'BOSS 恢复原回执时内容损坏'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_boss_output_put_interrupted', 'BOSS 产物上传中断'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_boss_output_readback_timeout', 'BOSS 产物上传后回读超时'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_boss_output_readback_mismatch', 'BOSS 产物上传后回读摘要异常'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_publication_rollback_after_asset_write', '写入资产后发布事务中断并回滚'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_publication_lease_lost_after_verified_upload', '产物归档校验后发布前失租'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_cancellation_after_download_preserves_delivery', '下载后收到取消仍按原单交付结算'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_publication_sigkill_before_commit', '核销写入且发布事务待提交时强杀进程'),
    ('tests/check_cancel_inflight.py', 'InFlight', 'test_download_failure_yields_to_ready_sibling', '首项下载超时不阻断已完成的兄弟项交付，接管后仅恢复原文件'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_task_query_nested_foreign_identity', '原号查询错误内嵌异单身份，隔离异单文案并接管核对'),
    ('tests/check_transport_faults.py', 'TransportFaults', 'test_boss_async_receipt_recovered_by_original_query', '异步原回执归档断线后仅查同一原号并交付'),
    ('tests/check_cancel_inflight.py', 'InFlight', 'test_expiry_preserves_pending_query_reference', '原任务查单异常后积分到期，保留受理状态及原错误编号'),
    ('tests/check_cancel_inflight.py', 'InFlight', 'test_expiry_preserves_uncertain_submission_reference', '提交未确认后积分到期，公开提示与内部诊断仍按原编号关联'),
]

EXPECTED_ERRORS = {
    'test_expiry_preserves_uncertain_submission_reference': [
        {'code': 'provider_submission_unknown', 'phase': 'submission', 'injection_point': 'test_expiry_preserves_uncertain_submission_reference', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
        {'code': 'direct_terminal_failed', 'phase': 'delivery', 'injection_point': 'test_expiry_preserves_uncertain_submission_reference', 'min_count': 1, 'max_count': 1, 'expected_data': {'failed_count': 1}},
    ],
    'test_expiry_preserves_pending_query_reference': [
        {'code': 'provider_task_pending', 'phase': 'status', 'injection_point': 'test_expiry_preserves_pending_query_reference', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
        {'code': 'direct_terminal_failed', 'phase': 'delivery', 'injection_point': 'test_expiry_preserves_pending_query_reference', 'min_count': 1, 'max_count': 1, 'expected_data': {'failed_count': 1}},
    ],
    'test_download_failure_yields_to_ready_sibling': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_download_failure_yields_to_ready_sibling', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
        {'code': 'direct_plan_missing', 'phase': 'submission', 'injection_point': 'test_download_failure_yields_to_ready_sibling', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_task_query_nested_foreign_identity': [
        {'code': 'provider_task_pending', 'phase': 'status', 'injection_point': 'test_task_query_nested_foreign_identity', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_boss_async_receipt_recovered_by_original_query': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_boss_async_receipt_recovered_by_original_query', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_input_fetch_timeout_no_intent': [
        {'code': 'direct_input_timeout', 'phase': 'input_validation', 'injection_point': 'test_input_fetch_timeout_no_intent', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_input_disconnect_no_intent': [
        {'code': 'direct_input_read', 'phase': 'input_validation', 'injection_point': 'test_input_disconnect_no_intent', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_input_pool_exhausted_no_intent': [
        {'code': 'direct_input_busy', 'phase': 'input_validation', 'injection_point': 'test_input_pool_exhausted_no_intent', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_input_digest_changed_release': [
        {'code': 'direct_input_changed', 'phase': 'input_validation', 'injection_point': 'test_input_digest_changed_release', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_input_short_read_release': [
        {'code': 'direct_input_size', 'phase': 'input_validation', 'injection_point': 'test_input_short_read_release', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_image_reference_upload_interrupted': [
        {'code': 'transport_failed', 'phase': 'submission', 'injection_point': 'test_image_reference_upload_interrupted', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
        {'code': 'provider_submission_unknown', 'phase': 'submission', 'injection_point': 'test_image_reference_upload_interrupted', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_submit_truncated_body': [
        {'code': 'transport_failed', 'phase': 'submission', 'injection_point': 'test_submit_truncated_body', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
        {'code': 'provider_submission_unknown', 'phase': 'submission', 'injection_point': 'test_submit_truncated_body', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_submit_conflicting_framing': [
        {'code': 'transport_failed', 'phase': 'submission', 'injection_point': 'test_submit_conflicting_framing', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
        {'code': 'provider_submission_unknown', 'phase': 'submission', 'injection_point': 'test_submit_conflicting_framing', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_submit_body_above_limit': [
        {'code': 'transport_failed', 'phase': 'submission', 'injection_point': 'test_submit_body_above_limit', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
        {'code': 'provider_submission_unknown', 'phase': 'submission', 'injection_point': 'test_submit_body_above_limit', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_submit_duplicate_json_identity': [
        {'code': 'provider_submission_unknown', 'phase': 'submission', 'injection_point': 'test_submit_duplicate_json_identity', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_submit_invalid_utf8': [
        {'code': 'provider_submission_unknown', 'phase': 'submission', 'injection_point': 'test_submit_invalid_utf8', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_submit_empty_response': [
        {'code': 'provider_submission_unknown', 'phase': 'submission', 'injection_point': 'test_submit_empty_response', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_submit_no_task_identity': [
        {'code': 'provider_submission_unknown', 'phase': 'submission', 'injection_point': 'test_submit_no_task_identity', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_task_query_timeout': [
        {'code': 'transport_timeout', 'phase': 'status', 'injection_point': 'test_task_query_timeout', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
        {'code': 'provider_task_pending', 'phase': 'status', 'injection_point': 'test_task_query_timeout', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_task_query_truncated': [
        {'code': 'transport_failed', 'phase': 'status', 'injection_point': 'test_task_query_truncated', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
        {'code': 'provider_task_pending', 'phase': 'status', 'injection_point': 'test_task_query_truncated', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_task_query_invalid_json': [
        {'code': 'provider_task_pending', 'phase': 'status', 'injection_point': 'test_task_query_invalid_json', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_task_query_foreign_identity': [
        {'code': 'provider_task_pending', 'phase': 'status', 'injection_point': 'test_task_query_foreign_identity', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_task_query_unrecognized_state': [
        {'code': 'provider_task_pending', 'phase': 'status', 'injection_point': 'test_task_query_unrecognized_state', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_task_query_conflicting_terminal': [
        {'code': 'provider_task_pending', 'phase': 'status', 'injection_point': 'test_task_query_conflicting_terminal', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_download_untrusted_redirect': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_download_untrusted_redirect', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_download_expired_ticket': [
        {'code': 'artifact_source_http', 'phase': 'collection', 'injection_point': 'test_download_expired_ticket', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0, 'http_status': 403}},
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_download_expired_ticket', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_download_socket_timeout': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_download_socket_timeout', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_download_premature_eof': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_download_premature_eof', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_download_declared_oversize': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_download_declared_oversize', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_download_wrong_mime': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_download_wrong_mime', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_verify_bad_image_container': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_verify_bad_image_container', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_verify_wrong_image_dimensions': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_verify_wrong_image_dimensions', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_verify_short_video': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_verify_short_video', 'min_count': 4, 'max_count': 4, 'expected_data': {'result_count': 0}},
    ],
    'test_verify_unexpected_audio_track': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_verify_unexpected_audio_track', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_boss_receipt_put_interrupted': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_boss_receipt_put_interrupted', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_boss_receipt_readback_timeout': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_boss_receipt_readback_timeout', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_boss_receipt_readback_hash_mismatch': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_boss_receipt_readback_hash_mismatch', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_boss_restore_interrupted': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_boss_restore_interrupted', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_boss_restore_corrupt': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_boss_restore_corrupt', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_boss_output_put_interrupted': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_boss_output_put_interrupted', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_boss_output_readback_timeout': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_boss_output_readback_timeout', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_boss_output_readback_mismatch': [
        {'code': 'artifact_collection_failed', 'phase': 'collection', 'injection_point': 'test_boss_output_readback_mismatch', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}},
    ],
    'test_publication_rollback_after_asset_write': [
        {'code': 'publication_interrupted', 'phase': 'publication', 'injection_point': 'test_publication_rollback_after_asset_write', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_publication_lease_lost_after_verified_upload': [
        {'code': 'lease_lost', 'phase': 'ownership', 'injection_point': 'test_publication_lease_lost_after_verified_upload', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}},
    ],
    'test_cancellation_after_download_preserves_delivery': [],
    'test_publication_sigkill_before_commit': [],
}
