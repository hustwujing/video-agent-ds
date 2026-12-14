"""Render static hosting and ordinary reverse proxying; admission belongs to API."""
import argparse
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from shared.runtime_config import api_capacity, value, validate
from shared.web_policy import content_security_policy


def render():
    root = Path(__file__).resolve().parents[1]
    public=root.parent/'updream-video-ds-public'
    http = (root / "deploy/nginx-http.conf").read_text()
    server = (root / "deploy/nginx.conf").read_text()
    # Bound physical upstream sockets independently from business admission.
    # The shared zone applies across all Nginx workers; tiny idle caches avoid
    # multiplying transport occupancy by worker_processes=auto.
    upstream_connections = ((api_capacity() * value('API_INSTANCE_COUNT')
                             + value('CLUSTER_SSE_CONNECTION_LIMIT')
                             + value('CLUSTER_RESOURCE_CONNECTION_LIMIT'))
                            // value('INGRESS_INSTANCE_COUNT'))
    if upstream_connections:
        http = http.replace('__XIAOBAI_UPSTREAM_CONNECTIONS__', str(upstream_connections))
    else:
        # Nginx max_conns=0 means unlimited, so a zero share must be standby.
        http = http.replace('max_conns=__XIAOBAI_UPSTREAM_CONNECTIONS__', 'down')
    server = server.replace('__XIAOBAI_UPSTREAM_RETRY__', str(value('QUEUE_RETRY_SECONDS')))
    server = re.sub(r"proxy_cache_valid 200 \d+s", f"proxy_cache_valid 200 {value('ADMISSION_CACHE_SECONDS')}s", server)
    http = http.replace('/var/lib/nginx/xiaobai', os.getenv('XIAOBAI_INGRESS_CACHE_ROOT', str(public/'cache')))
    server = server.replace('/var/lib/nginx/xiaobai-static', os.getenv('XIAOBAI_INGRESS_WAITING_ROOT', str(public/'static')))
    frontend=os.getenv('XIAOBAI_INGRESS_FRONTEND_ROOT',str(public/'frontend'))
    server=server.replace('/var/lib/nginx/xiaobai-frontend',frontend)
    for asset in ('index.html','studio.css','studio.js','backend.js','login.html','login.css','login.js','library.html','library.css','library.js','vendor/markdown-it.min.js'):
        server += (f'\nlocation = /updream-video-agent-ds/{asset} {{\n'
                   f'    alias {frontend}/{asset};\n'
                   '    add_header Cache-Control no-cache always;\n'
                   '    add_header Content-Security-Policy $xiaobai_frontend_csp always;\n'
                   '    add_header X-Content-Type-Options nosniff always;\n'
                   '    add_header Referrer-Policy no-referrer always;\n}\n')
    logs=os.getenv('XIAOBAI_INGRESS_LOG_ROOT',str(public/'logs'))
    temporary=os.getenv('XIAOBAI_INGRESS_TEMP_ROOT',str(public/'tmp'))
    for path in (frontend,logs,temporary,os.getenv('XIAOBAI_INGRESS_CACHE_ROOT',str(public/'cache')),os.getenv('XIAOBAI_INGRESS_WAITING_ROOT',str(public/'static'))):
        if not re.fullmatch(r'/[A-Za-z0-9_./@-]+',path):raise ValueError('Ingress paths must be absolute paths without Nginx special characters')
        ancestor=Path(path)
        while not ancestor.exists():ancestor=ancestor.parent
        if value('STORAGE_REQUIRE_DATA_DISK') and ancestor.stat().st_dev==Path('/').stat().st_dev:
            raise ValueError('Ingress files and temporary data must be on a data filesystem')
    server=re.sub(r'(location[^\n]*\{\n)',lambda match:match[0]+
        f'    access_log off;\n    error_log {logs}/nginx-error.log warn;\n'
        f'    client_body_temp_path {temporary}/client-body;\n    proxy_temp_path {temporary}/proxy;\n',server)
    boss=os.getenv('XIAOBAI_BOS_PUBLIC_ENDPOINT','https://boss-shjd.biliapi.net').rstrip('/')
    parsed=urlsplit(boss)
    if parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.path or parsed.query or parsed.fragment or any(c in boss for c in '";\n\r'):
        raise ValueError('BOSS public endpoint must be an HTTPS origin')
    http=http.replace('__XIAOBAI_FRONTEND_CSP__',content_security_policy(boss))
    return http, server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    validate()
    http, server = render()
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "nginx-http.conf").write_text(http)
    (args.output / "nginx.conf").write_text(server)
    print(f"Identical config for {value('INGRESS_INSTANCE_COUNT')} ingress instances: {args.output}; reload separately")


if __name__ == "__main__":
    main()
