"""Run a durable sandbox task through the provider control plane."""

from hashlib import sha256
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
from shlex import quote
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
import re
import secrets
import time

import httpx
import sandbox_commands
from e2b import Sandbox
from e2b.exceptions import FileNotFoundException, RateLimitException, SandboxException, TimeoutException

from aliyun import (APP, SANDBOX_USER, WORK_DIR, _configuration, collect, inventory, owned,
                    preparation_expired, preparation_timeout, sandbox_step, stage_runner, create_sandbox,
                    allocation, creation_rejection)
from shared import db, media, model_requests, sandbox_agents, sandbox_issues, telemetry as obs
from shared.errors import Failure, OperationError
from shared.error_diagnostics import report
from shared.objects import ObjectStore, digest
from shared.runtime_config import value as configured
from shared.settings import DATA, ROOT
from shared.workspace import require_file

CONTROL = WORK_DIR / "control"
RUNTIME = WORK_DIR / "runtime"
BUNDLE = WORK_DIR / "harness"
BYTES_LIMIT = configured("SANDBOX_MAX_INPUT_BYTES")
PRE_CONNECT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
UNCERTAIN_CREATE = (httpx.WriteError, httpx.WriteTimeout, httpx.ReadError,
                    httpx.ReadTimeout, httpx.RemoteProtocolError)


def retryable_observation(error):
    return isinstance(error, (httpx.TransportError, RateLimitException, TimeoutException))


def put(sandbox, path, data, *, atomic=False):
    path = str(path)
    temporary = path + ".pending" if atomic else path
    sandbox.files.write(temporary, data, user=SANDBOX_USER)
    if atomic:
        sandbox.files.rename(temporary, path, user=SANDBOX_USER)


def exists(sandbox, path):
    return sandbox.files.exists(str(path), user=SANDBOX_USER)


def read(sandbox, path):
    return sandbox.files.read(str(path), user=SANDBOX_USER)


def mkdir(sandbox, path):
    sandbox.files.make_dir(str(path), user=SANDBOX_USER)


def stage_runtime(sandbox, harness, template, image_harness, commands):
    mkdir(sandbox, WORK_DIR)
    with sandbox_step("capabilities"):
        stage_runner(sandbox, template or "sandbox-agent", commands)
        if template:
            probe = ("from PIL import Image; import numpy, cv2, av, moviepy, pydub; "
                     "assert numpy.asarray(Image.new('RGB', (2, 2))).shape == (2, 2, 3); "
                     "assert cv2.cvtColor(numpy.zeros((2, 2, 3), dtype=numpy.uint8), cv2.COLOR_BGR2GRAY).shape == (2, 2)")
            commands.run("python3 -c " + quote(probe),
                                 step='dependencies', user=SANDBOX_USER, timeout=25)
            if image_harness:
                command = "python3 -c 'import deepseek_harness'" if harness == "deepseek" else harness + " --version"
                commands.run(command, step='harness', user=SANDBOX_USER, timeout=18)
    mkdir(sandbox, CONTROL)
    mkdir(sandbox, RUNTIME)
    mkdir(sandbox, BUNDLE)
    for filename in ("runner.py", "model_transport.py", "code_tool.py", "activity.py"):
        put(sandbox, RUNTIME / filename, (ROOT / "sandbox-runtime" / filename).read_bytes())
    put(sandbox, RUNTIME / "task_contract.py", (ROOT / "shared" / "task_contract.py").read_bytes())
    put(sandbox, RUNTIME / "task_activity.py", (ROOT / "shared" / "task_activity.py").read_bytes())
    put(sandbox, RUNTIME / "sandbox_issues.py", (ROOT / "shared" / "sandbox_issues.py").read_bytes())
    if image_harness:
        return
    archive = DATA / "sandbox-runtime" / (harness + ".tar.gz")
    if not archive.is_file():
        raise OperationError(Failure("sandbox_harness_bundle_missing", "沙箱缺少所选 Harness 的安装包",
                                     "sandbox_capabilities", "使用排查编号检查运行镜像"))
    with archive.open("rb") as source:
        for number, chunk in enumerate(iter(lambda: source.read(8 * 1024**2), b"")):
            put(sandbox, BUNDLE / f"part-{number:04}", chunk)
    commands.run("cat harness/part-* | tar -xzf - -C harness && rm -f harness/part-*",
                         cwd=str(WORK_DIR), step='unpack', user=SANDBOX_USER, timeout=60)


def prepare_inputs(sandbox, job, spec, store, manifest, *, previous=()):
    folder = WORK_DIR / "inputs"
    mkdir(sandbox, folder)
    inputs = {item["key"]: item for item in previous}
    from shared.task_inputs import resolve
    for item in resolve(spec, job['conversation_id'], manifest, store):
        key = sha256(item['ref'].encode()).hexdigest()[:32]
        ref = item.pop('object_ref')
        input_ref = item.pop('ref')
        previous_input = inputs.get(key, {})
        old_roles = previous_input.get('roles', [])
        item['roles'] = sorted(set(old_roles + item['roles']))
        checksum = ref.get('sha256')
        if not checksum and previous_input.get('ref') == ref:
            checksum = previous_input.get('sha256')
        inputs[key] = {'key': key, **item, 'ref': ref, 'input_ref': input_ref, 'sha256': checksum}
    if len(inputs) > configured('SANDBOX_MAX_INPUT_FILES'):
        raise ValueError('沙箱选用的素材文件数量超过配置上限')
    if sum(item["size"] for item in inputs.values()) > BYTES_LIMIT:
        raise OperationError(Failure("sandbox_inputs_too_large", "任务素材总大小超过配置上限", "input_validation"))
    for key, item in inputs.items():
        extension = Path(item["name"]).suffix.lower()
        remote = folder / (key + (extension if re.fullmatch(r"\.[a-z0-9]{1,12}", extension) else ""))
        if not item['sha256'] or not exists(sandbox, remote):
            ref = item["ref"]
            # A seekable temporary file preserves normal SDK upload behavior.
            with TemporaryDirectory(dir=DATA / "tmp") as temp:
                source = Path(temp) / "input"
                store.get(ref, source)
                # Direct uploads are pinned by ETag, not a content-addressed key.
                # Hash their verified bytes before publishing the sandbox manifest.
                if not item['sha256']:
                    item['sha256'] = digest(source)['sha256']
                with source.open("rb") as data:
                    put(sandbox, remote, data, atomic=True)
        item["local_path"] = str(remote)
    return list(inputs.values())


def terminal_issue(diagnostic, job_id, execution_id):
    cause = None
    if diagnostic.get('code') == 'model_outcome_unknown':
        try:
            cause = model_requests.unknown_cause(job_id, execution_id)
        except Exception as error:
            report('sandbox.model_cause_lookup_failed', job_id=job_id, execution_id=execution_id,
                   error_type=type(error).__name__, error_code='model_outcome_unknown',
                   error_phase='model', side_effect_state='unknown')
    return sandbox_issues.public(diagnostic, gateway_cause=cause)


def revisions(job):
    with db.tx() as cur:
        cur.execute("SELECT revision,event_cursor,execution_id,execution_revision FROM sandbox_agent_jobs WHERE job_id=%s AND is_deleted=0", (job["id"],))
        state = cur.fetchone()
        limit=configured('SANDBOX_MAX_UPDATES')
        cur.execute("SELECT revision,payload FROM sandbox_agent_updates WHERE job_id=%s AND is_deleted=0 ORDER BY revision LIMIT %s", (job["id"],limit+1))
        rows=cur.fetchall()
        if len(rows)>limit:raise RuntimeError('Sandbox update history exceeds configured bound')
        return state, [db.decode(row["payload"]) for row in rows]


def events(sandbox, job, revision):
    cursor = revisions(job)[0]["event_cursor"]
    try:
        value = read(sandbox, CONTROL / f"events-{revision}.ndjson")
    except FileNotFoundException:
        return
    if len(value.encode()) > configured("SANDBOX_EVENT_BYTES"):
        raise ValueError("Sandbox event journal exceeds limit")
    records = [json.loads(line) for line in value.split("\n")[:-1] if line]
    sandbox_agents.commit_events(job, [row for row in records if row["sequence"] > cursor])


def allocation_pending(error=None):
    obs.event("sandbox.allocation_pending", error_type=type(error).__name__ if error else None)
    return OperationError(Failure("sandbox_allocation_pending", "正在核对沙箱创建结果", "sandbox_allocation",
                                  "平台正在确认本次创建状态", True, "unknown"))


def allocate(job, release, gateway_host):
    template, opts = _configuration()
    template = release or template
    jid, lease = job["id"], job["lease"]
    ttl = configured("SANDBOX_TASK_SECONDS") + configured("SANDBOX_TTL_BUFFER_SECONDS")
    if job["phase"] == "queued":
        media.progress(job, "sandbox_allocating")
        job=owned(jid, lease, {"phase": "allocating", "allocation_deadline": int(time.time()) + configured("SANDBOX_PREPARATION_SECONDS")})
        with sandbox_step("allocation"):
            for attempt in range(2):
                try:
                    sandbox,row = create_sandbox(job,template=template, timeout=ttl, secure=True,
                                             network={"allow_public_traffic": False, "deny_out": ["0.0.0.0/0"],
                                                      "allow_out": [gateway_host + "/32"]},
                                             api_headers={"Connection": "close"}, **opts)
                    break
                except PRE_CONNECT:
                    if attempt == 1:
                        raise
                    owned(jid, lease)
                except UNCERTAIN_CREATE as error:
                    raise allocation_pending(error) from error
        return sandbox, row
    row = owned(jid, lease)
    attempt=allocation(row) if not row['sandbox_id'] else None
    if attempt and (rejection:=creation_rejection(attempt)):raise rejection
    if preparation_expired(row):
        raise preparation_timeout()
    if not row["sandbox_id"]:
        try:
            ids = inventory(row, opts, attempt=attempt)
        except (httpx.TransportError, SandboxException) as error:
            raise allocation_pending(error) from error
        if ids:
            row = owned(jid, lease, {"sandbox_id": ids[0]}, allow_cancelled=True)
        elif int(time.time()) >= row["allocation_deadline"]:
            raise preparation_timeout()
        else:
            raise allocation_pending()
    with sandbox_step("connection"):
        return Sandbox.connect(row["sandbox_id"], **opts), row


def gateway_address():
    gateway = os.environ["XIAOBAI_GATEWAY_LOCAL"].rstrip("/")
    parsed = urlsplit(gateway)
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("Invalid internal model gateway origin")
    address = IPv4Address(parsed.hostname)
    if not address.is_private:
        raise ValueError("The sandbox gateway must use a private address")
    return gateway, str(address), parsed.port or (443 if parsed.scheme == "https" else 80)


def restrict_gateway(commands, host, port):
    command = (
        f"iptables -C OUTPUT -d {host}/32 -p tcp --dport {port} -j ACCEPT 2>/dev/null || "
        f"iptables -I OUTPUT 1 -d {host}/32 -p tcp --dport {port} -j ACCEPT; "
        f"iptables -C OUTPUT -d {host}/32 -j REJECT 2>/dev/null || "
        f"iptables -I OUTPUT 2 -d {host}/32 -j REJECT"
    )
    commands.run("set -e; " + command, step='network', user="root", timeout=15)


def prepare_execution(sandbox, job, spec, state, updates, store, manifest, gateway):
    revision = state["execution_revision"]
    path = CONTROL / f"input-{revision}.json"
    if exists(sandbox, path):
        request = json.loads(read(sandbox, path))
    else:
        from shared.task_sources import history
        user_requests = history([spec, *updates[:revision]])
        media.progress(job, "sandbox_input_transfer")
        inputs = prepare_inputs(sandbox, job, spec, store, manifest)
        expected = spec.get("expected_artifacts", [])
        contract = dict(spec)
        instructions = [spec["instruction"]]
        for update in updates[:revision]:
            inputs = prepare_inputs(sandbox, job, update, store, manifest, previous=inputs)
            contract.update({k: v for k, v in update.items() if k in ("input_mode", "result_mode", "expected_artifacts")})
            expected = update.get("expected_artifacts", expected)
            instructions.append("\n最新修改 " + update["instruction"])
        execution_id = db.ident()
        token = f"{job['id']}.{execution_id}.{secrets.token_hex(32)}"
        request = {"revision": revision, "execution_id": execution_id, "cursor": state["event_cursor"],
                   "instruction": "".join(instructions), "user_requests": user_requests,
                   "harness": spec["harness"], "model": spec["model"],
                   "image_harness": bool(spec.get("sandbox_template")),
                   "capability": token, "gateway": gateway, "expected_artifacts": expected,
                   **{k: contract[k] for k in ("protocol_version", "input_mode", "result_mode") if k in contract},
                   "runtime_options": {
                       "agent_retries": configured("SANDBOX_AGENT_RETRIES"),
                       "task_seconds": configured("SANDBOX_TASK_SECONDS"),
                       "code_timeout": configured("SANDBOX_CODE_TIMEOUT_SECONDS"),
                       "dsh_timeout": configured("SANDBOX_DSH_TIMEOUT_SECONDS"),
                       "event_bytes": configured("SANDBOX_EVENT_BYTES"),
                       "gateway_bytes": configured("GATEWAY_MAX_REQUEST_BYTES"),
                       "gateway_response_bytes": configured("GATEWAY_MAX_RESPONSE_BYTES"),
                       "gateway_timeout": configured("SANDBOX_GATEWAY_TIMEOUT_SECONDS"),
                       "deepseek_tokens": configured("GATEWAY_DEEPSEEK_OUTPUT_TOKENS"),
                   },
                   "inputs": [{k: v for k, v in item.items() if k != "ref"} for item in inputs]}
        put(sandbox, path, db.encode(request), atomic=True)

    if state["execution_id"] != request["execution_id"]:
        with db.tx() as cur:
            from shared.sandbox_authority import bind
            bind(cur,media.owned(cur,job,lock=True),request,revision)
    return request


def run(job, workspace, store, manifest):
    spec = db.decode(job["payload"])
    template = spec.get("sandbox_template", "")
    # Validate declared dependencies before allocating a remote sandbox.
    if job['phase'] == 'queued':
        from shared.task_inputs import resolve
        resolve(spec, job['conversation_id'], manifest)
    gateway, host, port = gateway_address()
    sandbox, row = allocate(job, template, host)
    jid, lease = job["id"], job["lease"]
    seconds = configured("SANDBOX_TASK_SECONDS")
    if row["phase"] == "allocating":
        media.progress(job, "sandbox_probing")
        commands = sandbox_commands.Commands(sandbox, row["allocation_deadline"])
        with sandbox_step("configuration"):
            restrict_gateway(commands, host, port)
        stage_runtime(sandbox, spec["harness"], template, bool(template), commands)
        row = owned(jid, lease, {"phase": "executing", "execution_deadline": int(time.time()) + seconds})

    state, updates = revisions(job)
    revision = state["execution_revision"]
    result_path = CONTROL / f"result-{revision}.json"
    if not exists(sandbox, result_path):
        events(sandbox, job, revision)
        if time.time() >= row["execution_deadline"]:
            raise OperationError(Failure("sandbox_task_timeout", "沙箱任务超过执行时限", "sandbox_execution"))
        if not exists(sandbox, CONTROL / f"launch-{revision}"):
            prepare_execution(sandbox, job, spec, state, updates, store, manifest, gateway)
            owned(jid, lease)
            command = (f"if mkdir control/launch-{revision} 2>/dev/null; then "
                       "PYTHONPATH=/workspace/edit/runtime:/workspace/edit/runner:/workspace/edit/harness/python "
                       f"python3 runtime/runner.py {revision}; fi")
            commands = sandbox_commands.Commands(sandbox, row["execution_deadline"])
            with sandbox_step("launch"):
                commands.run(command, background=True, cwd=str(WORK_DIR), step='launch', user=SANDBOX_USER,
                                     timeout=max(1, row["execution_deadline"] - int(time.time()) + 10))
        raise media.AwaitRemote("await_sandbox", configured("SANDBOX_POLL_SECONDS"))

    receipt = json.loads(read(sandbox, result_path))
    events(sandbox, job, revision)
    if receipt.get("execution_id") != state["execution_id"] or receipt.get("revision") != revision:
        raise OperationError(Failure("sandbox_receipt_invalid", "沙箱执行回执无法匹配原任务", "sandbox_receipt"))
    gaps = receipt.get('event_gaps')
    if isinstance(gaps, dict):
        for stream in ('activity', 'issue', 'report'):
            reason = gaps.get(stream)
            if reason in ('oversized', 'truncated', 'writer_gap', 'invalid', 'journal_full', 'missing', 'io'):
                obs.event('sandbox.event_gap', job_id=jid, revision=revision, stream=stream, reason=reason)
    if receipt["finished_at"] > row["execution_deadline"]:
        raise OperationError(Failure("sandbox_task_timeout", "沙箱任务超过执行时限", "sandbox_execution"))
    state, updates = revisions(job)
    if state["revision"] > revision:
        with db.tx() as cur:
            media.owned(cur, job, lock=True)
            cur.execute("UPDATE sandbox_agent_jobs SET execution_revision=revision,execution_id=NULL,capability_hash=NULL "
                        "WHERE job_id=%s AND execution_revision=%s AND is_deleted=0", (jid, revision))
        raise media.AwaitRemote("await_sandbox", 0, event_stage="agent_applying_update")
    runner = sandbox_issues.runner_failure(receipt.get('runner_failure'))
    if receipt.get("exit_code") != 0:
        diagnostic=sandbox_issues.diagnostic(obs.scrub(receipt.get("last_issue") or {}))
        kind = receipt.get('error_type')
        retries = receipt.get('agent_retries',0)
        issue = terminal_issue(diagnostic, jid, state['execution_id'])
        report("sandbox.agent_failed",job_id=jid, execution_id=state['execution_id'], revision=revision,
                  error_type=kind if isinstance(kind,str) and kind in sandbox_issues.RUNNER_ERRORS else 'OtherError',
                  error_code=issue['code'] if issue else 'sandbox_agent_failed',
                  error_phase=issue['phase'] if issue else 'sandbox_execution', runner_failure=runner,
                  harness_failure=sandbox_issues.harness_failure(receipt.get("harness_failure")),
                  diagnostic_sha256=diagnostic.get("stderr_tail_sha256"),
                  agent_retries=retries if type(retries) is int and 0 <= retries <= 1000 else None,
                  **{key:diagnostic[key] for key in ('transport_stage','transport_error_type','request_sent','response_bytes','http_status') if key in diagnostic})
        return {"ok": False, "status": "failed", "revision": revision, "title": spec["title"],
                "failure_reason": issue or {"code": "sandbox_agent_failed", "message": "沙箱执行助手未能完成任务",
                                            "phase": "sandbox_execution"}}
    expected = spec.get("expected_artifacts", [])
    for update in updates[:revision]:
        expected = update.get("expected_artifacts", expected)
    from shared.task_contract import delivery_error
    effective = dict(spec)
    for update in updates[:revision]:
        effective.update({k: v for k, v in update.items() if k in ('result_mode', 'expected_artifacts')})
    error = delivery_error(effective, receipt.get('task_result'), receipt.get('artifacts', []))
    if error:
        report('sandbox.delivery_failed',job_id=jid, execution_id=state['execution_id'], revision=revision,
               error_code=error['code'], error_phase='sandbox_delivery', runner_failure=runner)
        outcome = receipt.get('task_result') if isinstance(receipt.get('task_result'), dict) else {}
        return {'ok': False, 'status': 'failed', 'revision': revision, 'title': spec['title'],
                'task_status': outcome.get('status', 'failed'),
                'missing_inputs': outcome.get('missing_inputs', []),
                'failure_reason': {**error, 'phase': 'sandbox_delivery'}}
    media.progress(job, "sandbox_collecting")
    with sandbox_step("collection"):
        output = workspace / "results" / (jid + "-" + str(revision))
        value = collect(sandbox, output, receipt)
    return {"ok": True, "revision": revision, "title": spec["title"], "expected_artifacts": expected, "task_result": receipt.get("task_result"), **value}
