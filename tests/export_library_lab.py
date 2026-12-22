"""Temporary, loopback-only services for one real all-library export."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request

from scripts import export_session

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = ('schema', 'material_schema', 'credit_schema', 'direct_execution_schema', 'provider_cost_schema')


def database_name(work):
    # Preserve room for the shared offline advisory lock's prefix.
    return 'xiaobai_claim_check_export_' + work.name[:20]


def environment(work, previous):
    allowed = {'PATH', 'LANG', 'LC_ALL', 'TZ', 'CHROME_PATH', 'NODE_PATH', 'PLAYWRIGHT_BROWSERS_PATH',
               'MYSQL_ROOT_PASSWORD', 'XIAOBAI_DB_PORT', 'XIAOBAI_RUN_REAL_MATERIAL_EXPORT'}
    allowed.update('XIAOBAI_BOS_' + name for name in ('BUCKET', 'ACCESS_KEY_ID', 'SECRET_ACCESS_KEY',
                   'ENDPOINT', 'PUBLIC_ENDPOINT', 'REGION'))
    env = {k: previous[k] for k in allowed if k in previous}
    prefix = previous['XIAOBAI_BOS_PREFIX'] + '/verification/export-' + work.name
    env.update(PYTHONPATH=str(ROOT), HOME=str(work), TMPDIR=str(work / 'tmp'),
               XIAOBAI_DATA=str(work), XIAOBAI_SERVICE='isolated-export',
               XIAOBAI_DB_HOST='127.0.0.1', XIAOBAI_DB_NAME=database_name(work),
               XIAOBAI_DB_USER='export_' + work.name[:20], XIAOBAI_DB_PASSWORD=secrets.token_hex(24),
               XIAOBAI_BOS_PREFIX=prefix, XIAOBAI_LIBRARY_BOS_PREFIX=prefix + '/library',
               XIAOBAI_LIBRARY_SYNC_ENABLED='0', XIAOBAI_BOS_RETRIES='0',
               XIAOBAI_MEDIA_WORKER_COUNT='1', XIAOBAI_CLUSTER_LIBRARY_EXPORT_SLOTS='1',
               XIAOBAI_CLUSTER_LIBRARY_EXPORT_UPLOAD_SLOTS='1', XIAOBAI_LIBRARY_EXPORT_BATCH_SIZE='2',
               XIAOBAI_LIBRARY_EXPORT_MAX_BYTES=str(8 * 1024**2), XIAOBAI_LIBRARY_EXPORT_TIMEOUT_SECONDS='180',
               XIAOBAI_SECURE_COOKIE='0', XIAOBAI_COOKIE_PATH='/',
               XIAOBAI_REDIS_PREFIX='export:' + work.name + ':', XIAOBAI_REDIS_CLUSTER_MODE='0',
               XIAOBAI_SANDBOX_MODEL_DEEPSEEK='controlled', XIAOBAI_SANDBOX_HARNESSES='deepseek')
    env[export_session.SESSION] = work.name
    return env


def launch(output):
    """Re-import all settings in a clean interpreter, before connecting to any database."""
    from shared.storage_budget import require_shared_object_store, require_data_path
    require_shared_object_store()
    if not os.getenv('MYSQL_ROOT_PASSWORD'):
        raise ValueError('Isolated export requires disposable database provisioning')
    output = output.absolute()
    require_data_path(output.parent)
    artifacts = [output, output.with_suffix('.zip'), output.with_suffix('.png'),
                 output.with_name(output.stem + '-confirm.png'), output.with_suffix(output.suffix + '.owned')]
    if output.resolve() != output or any(p.exists() or p.is_symlink() for p in artifacts):
        raise ValueError('Isolated acceptance requires an unused output')
    if export_session.SESSION in os.environ:
        work = export_session.directory(os.environ[export_session.SESSION])
    else:
        work, _ = export_session.prepare()
    os.execve(sys.executable, [sys.executable, '-B', __file__, '--run', str(output)], environment(work, os.environ))


@contextmanager
def database(work):
    import pymysql
    from shared import maintenance, v4_schema
    from material_export_acceptance import write_new
    name, user = database_name(work), 'export_' + work.name[:20]
    if (not re.fullmatch('[a-f0-9]{32}', work.name) or os.environ['XIAOBAI_DB_NAME'] != name
            or os.environ['XIAOBAI_DB_USER'] != user or os.environ['XIAOBAI_DB_HOST'] != '127.0.0.1'):
        raise ValueError('Invalid disposable export database')
    root_password = os.environ.pop('MYSQL_ROOT_PASSWORD')
    def admin():
        return pymysql.connect(host='127.0.0.1', port=int(os.getenv('XIAOBAI_DB_PORT', '13307')),
                               user='root', password=root_password, autocommit=True, charset='utf8mb4',
                               connect_timeout=5, read_timeout=30, write_timeout=10)
    write_new(work / 'database.intent.json', dict(name=name, user=user))
    granted = completed = False
    try:
        with admin() as connection, connection.cursor() as cur:
            cur.execute('CREATE DATABASE `' + name + '` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
            cur.execute("CREATE USER %s@'%%' IDENTIFIED BY %s", (user, os.environ['XIAOBAI_DB_PASSWORD']))
            granted = True
            cur.execute("GRANT SELECT,INSERT,UPDATE,DELETE ON `" + name + "`.* TO %s@'%%'", (user,))
            # This fresh database has no writers. Use the normal trigger-reader protocol.
            with maintenance.offline(test_database=True):
                connection.select_db(name)
                for schema in SCHEMAS:
                    for statement in (ROOT / 'shared' / (schema + '.sql')).read_text().split(';'):
                        if statement.strip():
                            cur.execute(statement)
                v4_schema.install_trigger_reader(cur, runtime_account=(user, '%'))
        yield
        completed = True
    finally:
        if granted:
            with admin() as connection, connection.cursor() as cur:
                cur.execute("DROP USER %s@'%%'", (user,))
                if completed:
                    cur.execute('DROP DATABASE `' + name + '`')
            write_new(work / 'database.result.json', dict(execution_id=work.name, account_removed=True, database_removed=completed))


def port():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        return listener.getsockname()[1]


def ingress(work, api_port, frontend_port):
    from scripts.render_ingress import render
    nginx = work / 'nginx'
    nginx.mkdir()
    (nginx / 'logs').mkdir()
    for suffix in ('CACHE', 'WAITING', 'LOG', 'TEMP'):
        folder = nginx / suffix.lower()
        folder.mkdir()
        os.environ['XIAOBAI_INGRESS_' + suffix + '_ROOT'] = str(folder)
    os.environ['XIAOBAI_INGRESS_FRONTEND_ROOT'] = str(ROOT / 'frontend')
    http, server = render()
    if re.findall(r'\bserver\s+([^;]+);', http) != re.findall(r'\bserver\s+(127\.0\.0\.1:3458 max_conns=\d+);', http) or http.count('127.0.0.1:3458 ') != 1:
        raise ValueError('Unexpected upstream configuration')
    http = http.replace('127.0.0.1:3458 ', f'127.0.0.1:{api_port} ')
    server = server.replace('access_log off;', f'access_log {work}/nginx.log export;')
    config = (f'user root;\nworker_processes 1;\npid {nginx}/nginx.pid;\nerror_log stderr warn;\n'
              'events { worker_connections 512; }\nhttp { include /etc/nginx/mime.types;\n'
              f"log_format export '$msec $request_method $status';\naccess_log {work}/nginx.log export;\n"
              + http + f'\nserver {{ listen 127.0.0.1:{frontend_port};\n' + server + '\n} }\n')
    path = nginx / 'nginx.conf'
    path.write_text(config)
    return ['nginx', '-p', str(nginx), '-c', str(path)]


def wait_http(process, base):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + 25
    while process.poll() is None and time.monotonic() < deadline:
        try:
            with opener.open(base + '/healthz', timeout=1) as response:
                if json.loads(response.read(4096))['status'] == 'ok' and process.poll() is None:
                    return
        except OSError:
            time.sleep(.1)
    raise RuntimeError('Isolated HTTP service did not start')


@contextmanager
def services(work, logs):
    import redis
    from check_priority_dispatch import wait_owned_redis
    procs = []
    plain = {k: os.environ[k] for k in ('PATH', 'HOME', 'TMPDIR')}
    def start(role, argv, env, *, pass_fds=()):
        with logs[role].open('ab') as stream:
            process = subprocess.Popen(argv, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                       stdout=stream, stderr=subprocess.STDOUT, pass_fds=pass_fds)
        procs.append(process)
        return process
    try:
        redis_port = port()
        os.environ['XIAOBAI_REDIS_URL'] = f'redis://127.0.0.1:{redis_port}/0'
        redis_proc = start('redis', ['redis-server', '--dir', str(work), '--bind', '127.0.0.1',
                           '--port', str(redis_port), '--save', '', '--appendonly', 'no',
                           '--maxmemory', '128mb', '--maxmemory-policy', 'noeviction'], plain)
        with redis.Redis.from_url(os.environ['XIAOBAI_REDIS_URL'], socket_timeout=.5, socket_connect_timeout=.5) as client:
            wait_owned_redis(redis_proc, client)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            api_port = listener.getsockname()[1]
            api = start('api', [sys.executable, '-B', __file__, '--api', str(listener.fileno())],
                        {**os.environ, 'XIAOBAI_SERVICE': 'api'}, pass_fds=(listener.fileno(),))
        wait_http(api, f'http://127.0.0.1:{api_port}')
        media = start('media', [sys.executable, '-B', __file__, '--worker'],
                      {**os.environ, 'XIAOBAI_SERVICE': 'media-worker'})
        frontend_port = port()
        command = ingress(work, api_port, frontend_port)
        subprocess.run([*command, '-t'], check=True, timeout=10, env=plain, capture_output=True)
        frontend = start('nginx', [*command, '-g', 'daemon off;'], plain)
        base = f'http://127.0.0.1:{frontend_port}/updream-video-agent-ds'
        wait_http(frontend, base)
        if int((work / 'nginx/nginx.pid').read_text()) != frontend.pid:
            raise RuntimeError('Unexpected ingress PID')
        deadline = time.monotonic() + 15
        while not (work / 'worker-ready').exists():
            if media.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError('Export worker failed to start')
            time.sleep(.1)
        os.environ['XIAOBAI_REAL_FRONTEND'] = base
        yield
        if any(p.poll() is not None for p in procs):
            raise RuntimeError('Isolated service exited unexpectedly')
    finally:
        for process in reversed(procs):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
        if sys.exc_info()[0] is None and any(p.returncode not in (0, -signal.SIGTERM) for p in procs):
            raise RuntimeError('Isolated service shutdown was incomplete')


def worker(work):
    from shared import material_exports, material_export_worker
    material_exports.require_ready()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    threads = material_export_worker.start(stop)
    if len(threads) != 2:
        raise ValueError('Expected one export and one cleanup slot')
    (work / 'worker-ready').touch(mode=0o600, exist_ok=False)
    while not stop.wait(2):
        if not all(thread.is_alive() for thread in threads):
            raise RuntimeError('Export scheduler exited')
    from shared.material_export_delivery_worker import wake
    wake.set()
    for thread in threads:
        thread.join(timeout=5)
        if thread.is_alive():
            raise RuntimeError('Worker still active')


def main():
    from shared.runtime_config import validate
    from shared.storage_budget import require_shared_object_store
    from shared.settings import DATA
    os.umask(0o077)
    validate()
    require_shared_object_store()
    work = export_session.directory(os.environ[export_session.SESSION])
    if (os.getenv('XIAOBAI_RUN_REAL_MATERIAL_EXPORT') != '1' or DATA != work
            or os.getenv('XIAOBAI_DB_NAME') != database_name(work) or os.getenv('XIAOBAI_DB_HOST') != '127.0.0.1'
            or not os.environ['XIAOBAI_BOS_PREFIX'].endswith('/verification/export-' + work.name)
            or os.environ['XIAOBAI_LIBRARY_BOS_PREFIX'] != os.environ['XIAOBAI_BOS_PREFIX'] + '/library'):
        raise ValueError('Missing isolated export ownership')
    if len(sys.argv) == 3 and sys.argv[1] == '--api' and (work / 'started').is_file():
        import uvicorn
        with socket.socket(fileno=int(sys.argv[2])) as listener:
            if listener.family != socket.AF_INET or listener.getsockname()[0] != '127.0.0.1':
                raise ValueError('API listener must be an owned loopback socket')
            config = uvicorn.Config('api.main:app', access_log=False, log_level='warning')
            uvicorn.Server(config).run(sockets=[listener])
        return
    if sys.argv[1:] == ['--worker'] and (work / 'started').is_file():
        worker(work)
        return
    if len(sys.argv) != 3 or sys.argv[1] != '--run':
        raise ValueError('Use run_real_material_exports.py --scope all')
    from export_library_fixture import Library
    from run_real_material_exports import run
    work, logs = export_session.start(os.environ)
    (work / 'tmp').mkdir()
    with database(work), services(work, logs):
        fixture = Library(work)
        fixture.publish()
        run('all', Path(sys.argv[2]), list(logs.items()), library=fixture)
        if not fixture.released:
            raise RuntimeError('Isolated BOSS cleanup incomplete')
    if not export_session.completed(work):
        raise RuntimeError('Missing service logs or incomplete isolated teardown')


if __name__ == '__main__':
    main()
