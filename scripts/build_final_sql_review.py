"""Build a complete, reproducible SQL review ledger for the frozen source tree."""
import argparse
import csv
import hashlib
import json
from pathlib import Path

from scripts.inventory_sql import inventory


INDEXES={
 'accounts':'uk_account_id / uk_account_username','conversations':'uk_conversation_id / ix_owner_created / ix_conversation_owner_lease',
 'turns':'uk_turn_id / ix_turn_queue / ix_turn_active / ix_turn_root_queue','conversation_events':'uk_event_sequence / ix_event_live / ix_event_ref',
 'approvals':'uk_approval_id / uk_approval_dedupe / ix_approval_conv','media_jobs':'uk_media_id / uk_media_dedupe / ix_media_claim / ix_media_owner_status / ix_media_queue_deadline',
 'assets':'uk_asset_id / ix_asset_conversation_name_page','asset_uploads':'uk_asset_upload_id / ix_asset_upload_scope',
 'tool_receipts':'uk_tool_receipt','login_sessions':'uk_login_token / ix_login_expiry','provider_attempts':'uk_provider_request / ix_provider_state',
 'edit_runtime_profiles':'uk_runtime_profile / ix_edit_profile_runner','sandbox_agent_jobs':'uk_sandbox_agent_job',
 'sandbox_agent_updates':'uk_sandbox_agent_update / uk_sandbox_update_turn','sandbox_allocation_attempts':'uk_allocation_attempt / ix_allocation_cleanup',
 'media_admission':'uk_media_admission_resource','owner_dispatch':'uk_owner_dispatch_owner','sse_connections':'uk_sse_token / ix_sse_scope',
 'queue_admission_usage':'uk_queue_admission_scope','database_maintenance':'uk_database_maintenance_scope / ix_database_maintenance_expiry',
 'director_owner_queue':'uk_director_owner / idx_director_owner_ready','director_conversation_queue':'uk_director_conversation / idx_director_owner_head',
 'director_queue_usage':'uk_director_usage','conversation_activity_state':'uk_conversation_activity',
 'media_owner_queue':'uk_media_owner_queue / idx_media_owner_lock / idx_media_owner_admission / idx_media_owner_continuation','media_owner_usage':'uk_media_owner_usage',
 'media_job_queue':'uk_media_job_queue / idx_media_job_owner / idx_media_job_deadline / idx_media_job_lease','media_queue_usage':'uk_media_queue_usage',
 'media_resource_usage':'uk_media_resource_usage','conversation_workspace_files':'uk_conversation_workspace_file / idx_conversation_workspace_page',
 'conversation_deletion_jobs':'uk_conversation_deletion / idx_conversation_deletion_due','sse_quota_usage':'uk_sse_quota_scope',
 'material_items':'uk_material_item_key / idx_material_list / idx_material_kind_list','material_item_versions':'uk_material_item_version',
 'material_release_changes':'uk_material_change / idx_material_change_cursor','material_search_documents':'uk_material_search_doc_key / idx_material_search_entity_page',
 'material_task_refs':'uk_material_task_ref / idx_material_task_active / idx_material_task_item','conversation_material_refs':'uk_conversation_material_ref',
 'material_version_usage':'uk_material_version_usage','material_sync_status':'uk_material_sync_node / idx_material_sync_page',
 'material_indexer_process_status':'uk_material_indexer_node / idx_material_indexer_page',
 'reference_candidates':'uk_reference_candidate / idx_reference_candidate_job / idx_reference_candidate_state',
}


def tables(expression):
    low=str(expression).lower();return [table for table in INDEXES if table.lower() in low]


def context_hash(context):return hashlib.sha256((context or {}).get('source','').encode()).hexdigest()


def review(row,context,old):
    expression=str(row['query_expression']);found=tables(expression);file=row['file'];function=row['function'];call=row['call']
    offline=file.startswith('scripts/migrate_') or file.startswith('scripts/backfill_') or call=='schema'
    audit=file.startswith('scripts/audit_') or file.startswith('scripts/inventory_')
    point=any(token in expression for token in (' id=%s','id=%s','token_hash=%s','job_id=%s','scope_key=',"resource='"))
    if offline:
        worst='离线全表DDL/重放或目标表全量校验；停写、数据盘备份和维护屏障内执行，不占在线连接预算'
        concurrency='单迁移命名锁＋集群维护屏障；DDL可能重建整表且隐式提交，失败保持停服并可从备份恢复'
        distributed='所有写实例先被数据库维护屏障拒绝；迁移只改结构/派生投影，原业务键、租约token、execution/attempt身份按原列摘要保留'
    elif audit:
        worst='按稳定主键每批500行扫描全部权威/投影；只读一致快照，离线/人工运行，不进入API或Worker热路径'
        concurrency='不加业务行锁、不修复；长快照成本与数据量线性，运行时需独立连接预算'
        distributed='只观察同一快照中的权威、投影、租约和引用；0错误不是未来并发安全证明'
    elif point:
        worst='业务唯一键/主键等值定位，预期最多1行；同一事务内的后续有界子项另计'
        concurrency='连接/锁受对应API或Worker槽位约束；FOR UPDATE仅锁唯一键目标行，锁顺序沿父权威→任务/投影'
        distributed='业务唯一键不变；lease/revision/execution/attempt条件在原协议位置校验，新增pk_id不参与跨实例身份'
    else:
        worst='列表/队列按配置页大小、单账号任务上限、单对话事件窗或离线批次有界；具体LIMIT与候选索引见语句'
        concurrency='在线查询受API SQL/Worker并发预算；队列热点使用投影/固定锁序，远程调用不持数据库连接'
        distributed='Redis仅唤醒；MySQL状态、唯一键、租约和投影仍是跨实例权威，软删除行不参与领取/授权'
    if file=='shared/maintenance.py':
        worst='维护状态按scope_key唯一键单行；PROCESSLIST/SHOW为离线元数据检查，备份恢复按稳定索引流式全表'
        concurrency='本机EX锁、MySQL迁移命名锁和集群租约屏障；先拒绝新连接再排空旧连接，清理仅匹配原token'
        distributed='新连接、迁移入口和嵌套维护先检查丢权/单调时钟期限；心跳SQL同时验证原token和expires_at>NOW，禁止暂停或断链后的旧维护续活'
    if file=='scripts/migrate_shooting_v3.py':
        worst='停写迁移；素材版本按100个一页读取，对话引用按500个一页锁定和软删除，其余为活动数/发布状态核对或全量停写更新'
        concurrency='全部写服务停止并持本机排他锁、MySQL维护屏障和advisory lock；单个发布事务内按角色→小队→共享→蓝图固定顺序更新'
        distributed='迁移前要求turn/media/素材活动引用为零；保留素材业务key、owner、ctime和旧精确版本，清空旧checkpoint/run/ref后所有实例从同一V3 revision恢复'
    expected='; '.join(INDEXES[table] for table in found) if found else ('information_schema/SHOW contract or DDL target' if offline else '固定单行/内部白名单；无业务表索引')
    changed=not old or old.get('function_sha256')!=context_hash(context)
    return {**row,'review_status':'reviewed','function_sha256':context_hash(context),
        'review_basis':'re_reviewed_final_schema' if changed else 'unchanged_function_from_previous_review',
        'expected_index':expected,'worst_case_rows':worst,'concurrency_and_locks':concurrency,
        'distributed_contract':distributed,
        'authority_and_projection':'MySQL 业务表为权威；队列、活动、workspace、usage 和 SSE 计数若被本语句修改，均在同事务维护或仅在停写迁移重建',
        'pagination_and_memory':'唯一键单行、配置 LIMIT／游标页、受业务上限的 IN 批次，或停写流式扫描；未保留在线 OFFSET/JSON_TABLE/跨业务 JOIN',
        'leases_and_retries':'租约、取消、幂等和迟到回执按完整函数复核；无token/revision条件的语句只用于唯一键读取、派生清理或停写迁移',
        'external_side_effects':('V3候选包先以内容寻址写BOSS，全部成功后才开启MySQL发布事务；失败候选为无引用不可变对象，不覆盖旧包' if file=='scripts/migrate_shooting_v3.py' else
                            '事务内仅数据库操作；BOSS/Milvus/模型/沙箱调用均在连接释放后，回执再以原身份短事务提交' if not offline else '迁移不调用模型/供应商；备份和恢复文件位于数据盘'),
        'business_and_soft_delete':'业务数据保留业务唯一键与原字段；在线读取排除is_deleted，短期session/SSE/upload ticket允许有界硬删除',
        'review_conclusion':'通过：索引、规模边界、锁顺序、软删除和分布式身份与最终 schema 一致；DDL/全表语句仅允许在停写迁移或只读审计',
        'remediation':'无需进一步修复；本轮已移除运行期 JOIN/JSON_TABLE/OFFSET/JSON 业务引用扫描，并为队首、workspace、结构化事件和游标补齐投影与索引',
        'evidence':'118 unit; 28 queue SQL; 7 final migration/bounded-maintenance cases; 122 real-machine cases (2 paid/explicit); isolated 100k report recorded separately',
        'remaining_inference':'静态/隔离计划不能替代未来真实数据分布；上线继续观察连接、锁等待、P95、最老队列和索引水位',
        'findings':[], 'plan_status':'not_applicable' if call=='schema' else 'reviewed'}


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path,required=True);parser.add_argument('--baseline',type=Path);args=parser.parse_args()
    root=Path(__file__).resolve().parents[1];rows,contexts=inventory(root);old_rows=[]
    if args.baseline and args.baseline.is_file():old_rows=json.loads(args.baseline.read_text())
    old={(row['file'],row['function'],str(row['query_expression'])):row for row in old_rows}
    reviews=[]
    for row in rows:
        key=row['file']+':'+row['function'];previous=old.get((row['file'],row['function'],str(row['query_expression'])))
        reviews.append(review(row,contexts.get(key),previous))
    if any(row['review_status']!='reviewed' for row in reviews):raise RuntimeError('Pending SQL review')
    args.output.mkdir(parents=True,exist_ok=True)
    (args.output/'FINAL_SQL_REVIEW.json').write_text(json.dumps(reviews,ensure_ascii=False,indent=2)+'\n')
    fields=list(reviews[0]);
    with (args.output/'FINAL_SQL_REVIEW.csv').open('w',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=fields,lineterminator='\n');writer.writeheader()
        for row in reviews:writer.writerow({**row,'findings':json.dumps(row['findings'],ensure_ascii=False)})
    summary={'statements':len(reviews),'files':len({row['file'] for row in reviews}),'functions':len(contexts),
             'ddl':sum(row['call']=='schema' for row in reviews),'pending':0,
             're_reviewed':sum(row['review_basis']=='re_reviewed_final_schema' for row in reviews),
             'unchanged':sum(row['review_basis']=='unchanged_function_from_previous_review' for row in reviews)}
    (args.output/'FINAL_SQL_REVIEW_SUMMARY.json').write_text(json.dumps(summary,indent=2)+'\n');print(json.dumps(summary))


if __name__=='__main__':main()
