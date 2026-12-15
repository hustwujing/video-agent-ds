"""Read one bounded page of released-unknown provider records; never retry or cancel."""
import argparse
from datetime import datetime
import json

from shared import db


def page(*,limit=50,after=None,through=None,resource='provider'):
    definitions={
        'director_model':('director_model_requests','ix_director_model_review','id',
                 'id,input_id,request_id,state,provider_request_id,unconfirmed_until,review_at,error_code,is_deleted'),
        'model':('model_gateway_requests','ix_gateway_review','id',
                 'id,job_id,request_id,harness,state,provider_request_id,unconfirmed_until,review_at,error_code,is_deleted'),
        'provider':('provider_attempts','ix_provider_review','pk_id',
                    'pk_id,job_id,request_key,media_kind,state,task_id,unconfirmed_until,review_at,review_reason,is_deleted'),
        'sandbox':('sandbox_allocation_attempts','ix_allocation_review','id',
                   'id,job_id,attempt_no,allocation_token,sandbox_id,state,unconfirmed_until,review_at,review_reason,cleanup_receipt,is_deleted'),
    }
    if resource not in definitions:raise ValueError('Unsupported external resource')
    table,index,primary,columns=definitions[resource]
    if type(limit) is not int or not 1<=limit<=100:
        raise ValueError('limit must be 1..100')
    if after is not None and (len(after)!=2 or type(after[1]) is not int or after[1]<0):
        raise ValueError('Invalid review cursor')
    with db.connect() as connection,connection.cursor() as cur:
        cur.execute('SET SESSION MAX_EXECUTION_TIME=3000')
        cur.execute('START TRANSACTION READ ONLY')
        if through is None:
            cur.execute('SELECT NOW(6) AS deadline');through=cur.fetchone()['deadline']
        start,pk=after or (datetime(1970,1,1),0)
        cur.execute('SELECT '+columns+' FROM '+table+' FORCE INDEX('+index+') '
                    'WHERE review_at<=%s AND (review_at>%s OR (review_at=%s AND '+primary+'>%s)) '
                    'ORDER BY review_at,'+primary+' LIMIT %s',(through,start,start,pk,limit+1))
        rows=list(cur.fetchall());connection.rollback()
    more=len(rows)>limit;rows=rows[:limit]
    return {'report_only':True,'through':through,'records':rows,
            'next':([rows[-1]['review_at'],rows[-1][primary]] if more else None)}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--limit',type=int,default=50)
    parser.add_argument('--resource',choices=('provider','sandbox','model','director_model'),default='provider')
    parser.add_argument('--through',type=datetime.fromisoformat)
    parser.add_argument('--after-time',type=datetime.fromisoformat)
    parser.add_argument('--after-pk',type=int)
    args=parser.parse_args()
    if (args.after_time is None)!=(args.after_pk is None):parser.error('Both cursor components are required')
    print(json.dumps(page(limit=args.limit,through=args.through,resource=args.resource,
        after=None if args.after_time is None else (args.after_time,args.after_pk)),default=str))


if __name__=='__main__':main()
