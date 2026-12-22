"""Authenticated customer-only credit reads. No user-selectable owner or administrative operations."""
from contextlib import contextmanager
import logging
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from pymysql.err import MySQLError

from shared import credit_ledger as ledger, credit_views, db
from shared.error_diagnostics import exception_details, report
from shared.errors import Failure
from shared.runtime_config import value

from .auth import owner
from .pagination import decode_cursor, encode_cursor


router = APIRouter(prefix='/api/credits')


def _invalid():
    return HTTPException(422, Failure('credit_query_invalid', '积分查询参数无效', 'input_validation',
                                      '请从当前账号的积分流水首页重新查看'))


def _params(request, *fields):
    if len(request.scope['query_string']) > 256:
        raise _invalid()
    result = {}
    for name, val in request.query_params.multi_items():
        if name not in fields or name in result:
            raise _invalid()
        result[name] = val
    return result


def _cursor(uid, before):
    # Detect stale, cross-account browser pages. SQL always uses the authenticated owner.
    return encode_cursor(before, db.fingerprint(['credit-history', uid, before])[:24])


def _statement(uid, data):
    # Compare replies across a login change without returning the internal owner identifier.
    return dict(data, account_ref=db.fingerprint(['credits', uid])[:24])


def _page(request, uid):
    params = _params(request, 'page_size', 'cursor')
    raw = params.get('page_size', str(min(value('LIST_PAGE_SIZE'), ledger.MAX_PAGE)))
    if not re.fullmatch('[1-9][0-9]{0,2}', raw) or int(raw) > min(value('LIST_MAX_PAGE_SIZE'), ledger.MAX_PAGE):
        raise _invalid()
    before = None
    if 'cursor' in params:
        token = params['cursor']
        try:
            before, _ = decode_cursor(token, 2)
        except HTTPException:
            raise _invalid() from None
        if type(before) is not int or not 1 <= before < 2**63 or token != _cursor(uid, before):
            raise _invalid()
    return int(raw), before


@contextmanager
def _read():
    try:
        with db.tx() as cur:
            yield cur
    except ledger.LedgerError as error:
        if error.failure.code == 'credit_order_missing':
            raise HTTPException(404, error.failure) from None
        report('credit.read_conflict', level=logging.ERROR, error_code=error.failure.code, **exception_details(error))
        raise HTTPException(409, Failure('credit_read_conflict', '积分记录暂时无法核对', 'credit_settlement',
                                         '请保留原订单，提供排查编号联系管理员')) from None
    except MySQLError as error:
        report('credit.read_unavailable', level=logging.ERROR, error_code='credit_read_unavailable',
               **exception_details(error))
        raise HTTPException(503, Failure('credit_read_unavailable', '暂时无法读取积分记录', 'infrastructure',
                                         '保留原记录，稍后刷新查询', True),
                            headers={'Retry-After': str(value('QUEUE_RETRY_SECONDS'))}) from None


@router.get('/balance')
def read_balance(request: Request, uid: str = Depends(owner)):
    _params(request)
    with _read() as cur:
        return _statement(uid, credit_views.balance(cur, uid))


@router.get('/transactions')
def read_transactions(request: Request, uid: str = Depends(owner)):
    size, before = _page(request, uid)
    with _read() as cur:
        page = credit_views.transactions(cur, uid, limit=size, before_id=before)
    if page['has_more']:
        page['next_cursor'] = _cursor(uid, page['next_cursor'])
    return _statement(uid, page)


@router.get('/orders/{order_key}')
def read_order(order_key: str, request: Request, uid: str = Depends(owner)):
    _params(request)
    if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}', order_key):
        raise _invalid()
    with _read() as cur:
        return _statement(uid, credit_views.order(cur, uid, order_key))
