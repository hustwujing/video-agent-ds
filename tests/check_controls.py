"""Exercise cancellation races and provider receipts without spending generation credits."""
from os import environ
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.main import app
from shared import db, media, media_queue, provider, telemetry as obs, turns
from shared.accounts import create
from shared.errors import media_failure

sent = []


def runner(argv):
    action = "generate" if "generate" in argv else "wait"
    sent.append(action)
    if action == "generate":
        assert "--wait" not in argv
        assert len(argv[argv.index("--idempotency-key") + 1]) <= 64
        return {"ok": True, "data": {"task_id": "receipt-test"}}
    if sent.count("wait") == 1:
        return {"ok": False, "error": {"code": "TASK_TIMEOUT"}}
    return {"ok": True, "data": {"task": {"task_id": "receipt-test", "status": "completed"}}}


def main():
    if not environ.get('XIAOBAI_DB_NAME', '').startswith('xiaobai_claim_check_'):
        raise RuntimeError('Control fault tests require a disposable database')
    client = TestClient(app)
    cid, tid, jid, lease = (db.ident() for _ in range(4))
    account = {"username": "control-" + cid[:12], "password": db.ident()}
    uid = create(**account)
    try:
        with db.tx() as cur:
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,lease,lease_until) "
                        "VALUES (%s,%s,'control test',%s,%s,NOW(6)+INTERVAL 1 MINUTE)",
                        (cid, uid, "session-"+cid, lease))
            cur.execute("INSERT INTO turns(id,conversation_id,source,dedupe_key,payload,status,owner_id)SELECT %s,%s,'user',%s,'{}','running',c.owner_id FROM conversations c WHERE c.id=%s", (tid,cid,tid,cid))
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,"
                        "status,phase,lease,lease_until) VALUES (%s,%s,%s,%s,'run','run_generation',%s,'{}',"
                        "'running','executing',%s,NOW(6)+INTERVAL 1 MINUTE)", (jid,cid,uid,tid,db.fingerprint(jid),lease))
            from generation_fixtures import authorize
            scope = authorize(cur, jid, ['shot_01', 'failed-shot', 'shot_02'], run_id='run')
            cur.execute('SELECT id,owner_id,kind,generation_domain,status,phase,next_at,queue_deadline,execution_bucket,sandbox_bucket FROM media_jobs WHERE id=%s',(jid,))
            media_queue.enqueue(cur,cur.fetchone())
        assert client.post("/api/login",json=account).status_code == 200
        stop = client.post(f"/api/conversations/{cid}/turns/{tid}/cancel")
        assert stop.json()["status"] == "cancelling" and stop.headers["x-trace-id"]
        assert turns.finish({"id":cid,"lease":lease,"owner_id":uid},{"id":tid},checkpoint={"discard":"yes"}) == "cancelled"
        with db.tx() as cur:
            cur.execute("SELECT checkpoint FROM conversations WHERE id=%s",(cid,))
            assert cur.fetchone()["checkpoint"] is None
        command = ["updream","--project","100","generate","video","--model",scope["generation_settings"]["model"],"--idempotency-key","first","--wait"]
        with patch.dict(environ,{"XIAOBAI_MEDIA_JOB_ID":jid,"XIAOBAI_MEDIA_JOB_LEASE":lease}):
            result = provider.submit_and_wait(command,"shot_01","primary",runner)
            assert result["error"]["code"] == "PROVIDER_PENDING"
            responses = iter([
                {"ok": True, "data": {"task_id": "terminal-test"}},
                {"ok": True, "data": []},
                {"ok": True, "data": {"task": {"status": "failed", "error": {"code": "FACE_AUDIT_REJECTED"}}}},
            ])
            def poll(argv):
                return next(responses)

            assert provider.submit_and_wait(command, "failed-shot", "primary", poll)["error"]["code"] == "PROVIDER_PENDING"
            failed = provider.submit_and_wait(command, "failed-shot", "primary", poll)
            assert failed["error"]["code"] == "FACE_AUDIT_REJECTED"
            assert provider.submit_and_wait(command, "failed-shot", "primary", poll) == failed
            failure = media_failure({"ok": False,
                                     "design_results": [{"status": "completed", "attempts": [{"error": {"code": "AUTH_INVALID"}}]}],
                                     "video_results": [{"status": "failed", "shot_id": "failed-shot", "error": failed["error"]}]},
                                    "run_generation")
            assert failure.code == "provider_task_content_rejected" and "failed-shot" in failure.message
            assert failure.phase == "execution" and failure.side_effect_state == "accepted"
            url = f"/api/conversations/{cid}/jobs/{jid}/cancel"
            assert client.post(url).json()["status"] == "cancelling"
            blocked = provider.submit_and_wait(command,"shot_02","primary",runner)
            assert blocked["error"]["code"] == "GENERATION_NOT_SUBMITTED"
            assert provider.submit_and_wait(command,"shot_01","primary",runner)["ok"]
            assert sent == ["generate","wait","wait"], sent
        job = {"id":jid,"conversation_id":cid,"turn_id":tid,"run_id":"run",
               "kind":"run_generation","lease":lease}
        with db.tx() as cur:
            cur.execute("SELECT task_id,state FROM provider_attempts WHERE job_id=%s AND item_id='shot_01'",(jid,))
            assert cur.fetchone() == {"task_id":"receipt-test","state":"completed"}
        # Production Worker can claim the continuation after this transaction.
        assert media.finish(job,result={"ok":True}) == "cancelled"
        error = client.post("/api/register",json={"username":"", "password": "invalid"}).json()
        assert error["error"]["code"] == "invalid_input" and error["error"]["reference"]
        assert obs.scrub({"Authorization":"opaque", "prompt":"ok"})["Authorization"]=="[REDACTED]"
        assert obs.scrub(["--api-key","opaque"])[1]=="[REDACTED]"
        print("turn cancel wins race, generation soft cancel reconciles original receipt, HTTP errors and redaction verified")
    finally:
        with db.tx() as cur:
            cur.execute("DELETE FROM provider_attempts WHERE job_id=%s",(jid,))
            for table in ("conversation_events","media_jobs","turns"):
                cur.execute(f"DELETE FROM {table} WHERE conversation_id=%s",(cid,))
            cur.execute("DELETE FROM conversations WHERE id=%s",(cid,))
            cur.execute("DELETE FROM login_sessions WHERE owner_id=%s",(uid,))
            cur.execute("DELETE FROM accounts WHERE id=%s",(uid,))


if __name__ == "__main__":
    main()
