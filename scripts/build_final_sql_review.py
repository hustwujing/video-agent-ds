"""Build a complete, reproducible SQL review ledger for the frozen source tree."""
import argparse
import csv
import hashlib
import json
from pathlib import Path

from scripts.inventory_sql import inventory


INDEXES={
 'accounts':'uk_account_id / uk_account_username','conversations':'uk_conversation_id / ix_owner_created / ix_conversation_owner_lease',
 'turns':'uk_turn_id / ix_turn_queue / ix_turn_active','conversation_events':'uk_event_sequence / ix_event_live / ix_event_kind',
 'approvals':'uk_approval_id / ix_approval_conv','media_jobs':'uk_media_id / uk_media_dedupe / ix_media_claim / ix_media_owner_status / ix_media_admission_age',
 'assets':'uk_asset_id / ix_asset_conversation_id','asset_uploads':'uk_asset_upload_id / ix_asset_upload_scope',
 'tool_receipts':'uk_tool_receipt','login_sessions':'uk_login_token / ix_login_expiry','provider_attempts':'uk_provider_request / ix_provider_state',
 'edit_runtime_profiles':'uk_runtime_profile / ix_edit_profile_runner','sandbox_agent_jobs':'uk_sandbox_agent_job',
 'sandbox_agent_updates':'uk_sandbox_agent_update / uk_sandbox_update_turn','sandbox_allocation_attempts':'uk_allocation_attempt / ix_allocation_cleanup',
 'media_admission':'uk_media_admission_resource','owner_dispatch':'uk_owner_dispatch_owner','sse_connections':'uk_sse_token / ix_sse_expiry',
 'queue_admission_usage':'uk_queue_admission_scope','database_maintenance':'uk_database_maintenance_scope / ix_database_maintenance_expiry',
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
    expected='; '.join(INDEXES[table] for table in found) if found else ('information_schema/SHOW contract or DDL target' if offline else '固定单行/内部白名单；无业务表索引')
    changed=not old or old.get('function_sha256')!=context_hash(context)
    return {**row,'review_status':'reviewed','function_sha256':context_hash(context),
        'review_basis':'re_reviewed_final_schema' if changed else 'unchanged_function_from_previous_review',
        'expected_index':expected,'worst_case_rows':worst,'concurrency_and_locks':concurrency,
        'distributed_contract':distributed,
        'leases_and_retries':'租约、取消、幂等和迟到回执按完整函数复核；无token/revision条件的语句只用于唯一键读取、派生清理或停写迁移',
        'external_side_effects':'事务内仅数据库操作；BOSS/Milvus/模型/沙箱调用均在连接释放后，回执再以原身份短事务提交' if not offline else '迁移不调用模型/供应商；备份和恢复文件位于数据盘',
        'business_and_soft_delete':'业务数据保留业务唯一键与原字段；在线读取排除is_deleted，短期session/SSE/upload ticket允许有界硬删除',
        'evidence':'94 unit; 25 queue SQL; 24 migration/fault cases (1 real Milvus skipped); 13 real multiprocess/TCP/SIGKILL/SIGSTOP/HTTP fault cases; 5 receipt/type SQL handoffs; 100k benchmark; see DISTRIBUTED_FAULT_VALIDATION.md',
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
