"""Opt-in HTTP turnover test, using only disposable loopback dependencies."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import sys
import time

import pymysql

import run_ultimate_100k as lab


class LocalDocker(HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(15)
        self.sock.connect('/var/run/docker.sock')


def docker(method, path, payload=None, *, status=200):
    # Only the host's cached image. No pull, remote Docker URL or host bind mounts.
    connection = LocalDocker('localhost', timeout=15)
    try:
        connection.request(method, path, json.dumps(payload).encode() if payload else None,
                           headers={'Content-Type':'application/json'})
        response = connection.getresponse()
        data = response.read(262145)
        if response.status != status or len(data) > 262144:
            raise RuntimeError(f'Local Docker {method} returned {response.status}')
        return json.loads(data) if data else {}
    finally:
        connection.close()


@contextmanager
def owned_mysql():
    key = secrets.token_hex(12)
    password = secrets.token_hex(24)
    image = 'docker.m.daocloud.io/library/mysql:8.0'
    details = docker('POST', '/containers/create?name=ds-arrival-' + key, {
        'Image':image, 'Env':['MYSQL_ROOT_PASSWORD=' + password, 'MYSQL_ROOT_HOST=%'],
        'Cmd':['--mysqlx=OFF', '--skip-name-resolve', '--skip-log-bin', '--innodb-buffer-pool-size=384M'],
        'Labels':{'ds.arrival':key},
        'HostConfig':{'NetworkMode':'bridge', 'Memory':2 * 1024**3, 'NanoCpus':4 * 10**9, 'PidsLimit':128,
                      'Tmpfs':{'/var/lib/mysql':'size=1024m,nosuid,nodev,noexec'},
                      'PortBindings':{'3306/tcp':[{'HostIp':'127.0.0.1','HostPort':'0'}]}}
    }, status=201)
    container = details['Id']
    assert re.fullmatch('[0-9a-f]{64}', container)
    path = '/containers/' + container
    try:
        docker('POST', path + '/start', status=204)
        info = docker('GET', path + '/json')
        assert info['Id'] == container and info['Config']['Labels']['ds.arrival'] == key
        endpoint, = info['NetworkSettings']['Ports']['3306/tcp']
        assert endpoint['HostIp'] == '127.0.0.1'
        number = int(endpoint['HostPort'])
        assert 1024 < number < 65536 and number not in (3306,13307)

        def ready():
            if not docker('GET', path + '/json')['State']['Running']:
                raise RuntimeError('Isolated database exited')
            try:
                with pymysql.connect(host='127.0.0.1', port=number, user='root', password=password,
                                     connect_timeout=2, read_timeout=2, write_timeout=2) as db, db.cursor() as cur:
                    cur.execute('SELECT @@hostname,VERSION()')
                    hostname, version = cur.fetchone()
                    assert hostname == container[:12] and version.startswith('8.0.')
                    return version
            except pymysql.MySQLError:
                return None
        version = lab.until(ready, 50, 'isolated DB startup timeout')
        os.environ.update(MYSQL_ROOT_PASSWORD=password, XIAOBAI_DB_HOST='127.0.0.1', XIAOBAI_DB_PORT=str(number))
        print(json.dumps(dict(event='owned_mysql_ready', version=version)), flush=True)
        yield
    finally:
        docker('DELETE', path + '?force=1&v=1', status=204)
        docker('GET', path + '/json', status=404)
        print(json.dumps(dict(event='owned_mysql_removed')), flush=True)


def arrivals(work, count, base, env, processes, report):
    start = time.time() + 4
    size = count // (32 if count == 100000 else 4)
    workers = []
    for group, first in enumerate(range(0, count, size)):
        worker = lab.server_process([sys.executable, str(Path(lab.__file__).resolve()), '--actors', str(work),
                                     str(first), str(size), base, work.name, str(start), f'127.0.{group+1}.1'],
                                    env, work / f'actor-{group}.log')
        workers.append(worker)
        processes.append(worker)
    limit = time.monotonic() + 45
    for worker in workers:
        assert worker.wait(timeout=max(.1, limit - time.monotonic())) == 0
    rows = []
    for path in work.glob('actors-*.json'):
        assert path.stat().st_size < 2**20
        rows.extend(json.loads(path.read_text()))
    assert len(rows) == count and {row['index'] for row in rows} == set(range(count))
    planned = {lab.identity(work.name, row['index'])[1]:row['status'] for row in rows}
    observed = {}
    stamps = []
    with (work / 'nginx/access.log').open() as stream:
        for n, line in enumerate(stream):
            assert n < count + 10
            timestamp, elapsed, code, uri = line.strip().split(' ', 3)
            match = re.search('/api/conversations/([0-9a-f]{32})/messages$', uri)
            if match:
                assert match[1] not in observed
                observed[match[1]] = int(code)
                stamps.append(float(timestamp)-float(elapsed))
    sent = [r['sent'] for r in rows]
    stamps.sort()
    peak = left = 0
    for pos, at in enumerate(stamps):
        while stamps[left] <= at-1:
            left += 1
        peak = max(peak, pos-left+1)
    delays = sorted((r['done']-r['sent'])*1000 for r in rows)
    accepted = [row for row in rows if row['status']==202]
    waiting = [row for row in rows if row['status'] in (429,503)]
    report.update(http_status=dict(Counter(row['status'] for row in rows)), unique_ingress=len(observed),
                  peak_rps=peak, client_span=round(max(sent)-min(sent),3),
                  ingress_span=round(max(stamps)-min(stamps),3) if stamps else None,
                  response_ms=[round(delays[count*p//100],2) for p in (50,95,99)],
                  retry_headers=sum(row.get('retry_header', False) for row in waiting),
                  retry_seconds=dict(Counter(row['retry_after'] for row in waiting)))
    lab.atomic(work / 'report.json', report)
    print(json.dumps({key:report[key] for key in ('http_status','ingress_span','peak_rps','retry_headers')}), flush=True)
    assert observed == planned and len(observed) == count
    assert len(accepted) == 3 and len(accepted)+len(waiting) == count
    assert report['retry_headers'] == len(waiting)
    assert report['client_span'] <= 10 and report['ingress_span'] <= 10
    return accepted, sorted(waiting, key=lambda row:row['done']+row['retry_after'])


def counts(expected):
    from shared import db
    with db.tx() as cur:
        cur.execute('SELECT running_count FROM director_queue_usage WHERE is_deleted=0 LIMIT 64')
        assert sum(row['running_count'] for row in cur.fetchall()) == expected
        cur.execute("SELECT owner_id,active_count FROM queue_admission_usage WHERE category='dialogue' "
                    "AND active_count<>0 AND is_deleted=0 LIMIT 8")
        rows = cur.fetchall()
        assert len(rows) == expected*2
        for grouped in (True, False):
            assert sum(row['active_count'] for row in rows if row['owner_id'].startswith('#')==grouped) == expected
        cur.execute('SELECT id FROM conversations WHERE lease IS NOT NULL LIMIT 4')
        assert len(cur.fetchall()) == expected


def post(base, nonce, row):
    _, cid, rid, cookie = lab.identity(nonce,row['index'])
    reply = json.loads(lab.request(base, '/api/conversations/'+cid+'/messages', cookie=cookie,
                                   body={'text':'终极压力任务 '+cid,'request_id':rid}))
    return {**row,'turn_id':reply['turn_id']}


def batch(apis, nonce, rows, seen):
    from shared import turns, db
    expected = {lab.identity(nonce,r['index'])[1]:(lab.identity(nonce,r['index']), r['turn_id']) for r in rows}
    assert len(expected)==3 and not seen.intersection(expected)
    seen.update(expected)
    with ThreadPoolExecutor(3) as workers:
        jobs = list(workers.map(lambda _:lab.until(turns.claim, 8,'No available director turn'), range(3)))
        assert {c['id'] for c,_ in jobs} == set(expected)
        counts(3)
        started = time.time()

        def answer(job):
            c, turn = job
            (uid, cid, rid, cookie), tid = expected[c['id']]
            assert (uid, tid, 'user:'+rid) == (c['owner_id'], turn['id'], turn['dedupe_key'])
            assert turns.input_text(turn) == '终极压力任务 '+cid
            with db.tx() as cur:
                db.fence(cur, cid, c['lease'])
                db.event(cur, cid, 'assistant.message', {'text':'已完成 '+cid}, tid)
            assert turns.finish(c,turn)=='completed'
            for api in apis:
                events = json.loads(lab.request(api,'/api/conversations/'+cid+'/history',cookie=cookie))['events']
                assert all(e['turn_id']==tid for e in events)
                kinds = [e['kind'] for e in events]
                for kind in ('turn.started','assistant.message','turn.completed'):
                    assert kinds.count(kind)==1
                assert events[kinds.index('assistant.message')]['payload']['text']=='已完成 '+cid
            return tid
        completed = list(workers.map(answer, jobs))
    counts(0)
    return dict(started=started,released=time.time(),completed=len(completed),peaks=[3,0])


class IsolatedArrival:
    case_id = 'isolated_arrival_turnover'
    collection = report = None

    def __init__(self, users):
        self.users = users
        self.selector = f'{users} HTTP messages, controlled director replies'

    def exercise(self, base, ports, env, processes, logs, ready, report):
        from shared import db
        work = Path(env['ULTIMATE_WORK'])
        apis = [f'http://127.0.0.1:{p}' for p in ports]
        report.update(preflight=self.users<100000, title='隔离消息到达及配额周转', release_ready=False)
        accepted, waiting = arrivals(work,self.users,base,env,processes,report)
        seen = set()
        report['waves'] = [batch(apis,work.name,accepted,seen)]
        # Retry only specific known rejections, with their original text, ID and cookie.
        for rows in (waiting[:3], waiting[-3:]):
            delay = max(row['done']+row['retry_after'] for row in rows) - time.time()
            assert delay <= 60
            time.sleep(max(0,delay))
            replacement = [post(base,work.name,row) for row in rows]
            wave = batch(apis,work.name,replacement,seen)
            wave['retry_after'] = [row['retry_after'] for row in rows]
            report['waves'].append(wave)
            lab.atomic(work / 'report.json', report)
        # A duplicate on the other API must resolve to the original completed turn.
        for api in apis:
            assert post(api,work.name,accepted[0])['turn_id'] == accepted[0]['turn_id']
        report['cross_api_replays'] = 2
        with db.tx() as cur:
            cur.execute("SELECT conversation_id,status FROM turns LIMIT 10")
            turns = cur.fetchall()
            assert len(turns)==len(seen)==9
            assert {t['conversation_id'] for t in turns if t['status']=='completed'}==seen
        report.update(completed_users=len(seen), remaining_waiting=self.users-len(seen))
        assert all(p.poll() is None for p in processes[:4])
        assert all(ready(p) for p in ports)


def main():
    if not __debug__ or sys.argv[1:] not in (['--preflight'], ['--100k']):
        raise RuntimeError('Explicit --preflight or --100k required with assertions enabled')
    os.umask(0o077)
    allowed = {key:os.environ[key] for key in ('PATH','LANG','TZ') if key in os.environ}
    os.environ.clear()
    os.environ.update(allowed)
    cores = sorted(os.sched_getaffinity(0))
    assert len(cores) >= 32
    os.sched_setaffinity(0,cores[:20])
    os.nice(5)
    def interrupted(*args):
        raise TimeoutError('isolated arrival interrupted')
    signal.signal(signal.SIGTERM,interrupted)
    signal.signal(signal.SIGALRM,interrupted)
    signal.alarm(210)
    from scripts import ultimate_session
    work, _ = ultimate_session.prepare(os.environ)
    os.environ[ultimate_session.SESSION] = work.name
    os.environ['XIAOBAI_DATA'] = str(work)
    instance = IsolatedArrival(100000 if sys.argv[1]=='--100k' else 1000)
    with owned_mysql():
        lab.run(mixed=instance)
    signal.alarm(0)
    report = instance.report
    telemetry = report['telemetry']
    assert report['status']=='workload_completed' and telemetry['samples'] and not telemetry['errors']
    assert telemetry['redis']['peak']['evicted_keys']==0
    assert telemetry['shared_cgroup']['baseline']['oom_kills']==telemetry['shared_cgroup']['end']['oom_kills']
    assert instance.collection and not instance.collection['missing']
    assert all(s['complete'] and s['bytes'] for s in instance.collection['sources'][:2])
    signals = Counter((row['event'],row.get('error_code')) for row in instance.collection['observations']
                      if row['signals'])
    assert signals and set(signals) <= {('http.admission.rejected','http_admission_rejected'),
                                        ('admission.rejected','queue_admission_rejected'),
                                        ('http.server.end','queue_admission_rejected')}, signals
    report['expected_signal_counts'] = {event:count for (event,_), count in signals.items()}
    report['status'] = 'protocol_passed' if instance.users==100000 else 'preflight_passed'
    telemetry['mysql_global_shared'] = False
    lab.atomic(work / 'report.json',report)
    print(json.dumps(dict(event=report['status'],count=instance.users,completed=report['completed_users'],
                          waiting=report['remaining_waiting'],samples=telemetry['samples'])),flush=True)


if __name__ == '__main__':
    main()
