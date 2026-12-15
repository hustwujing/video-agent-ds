"""No-SQL protocol fixtures only; lifecycle suites exercise the real SQL ledger."""
from contextlib import contextmanager
from uuid import uuid4
from unittest.mock import patch
from shared import director_model_requests


@contextmanager
def protocol_only_ledger():
    def reserve(session, lease, input_id, digest):
        return {'request_id':uuid4().hex,'turn_id':input_id}
    with patch.object(director_model_requests,'reserve',side_effect=reserve), \
         patch.object(director_model_requests,'finish'), \
         patch.object(director_model_requests,'record_identity'):
        yield
