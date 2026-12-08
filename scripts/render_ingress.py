"""Render this ingress's share of cluster limits; does not reload Nginx."""
import argparse
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from shared.runtime_config import allocation, value, validate


def render():
    root = Path(__file__).resolve().parents[1]
    http = (root / "deploy/nginx-http.conf").read_text()
    server = (root / "deploy/nginx.conf").read_text()
    for category in ("entry", "login", "register", "submit", "sse_connect"):
        # Nginx supports integer requests/minute, allowing less than 1 request/sec.
        rate = value("CLUSTER_" + category.upper() + "_RPS") * 60 // value("INGRESS_INSTANCE_COUNT")
        if rate == 0:
            raise ValueError(f"No {category} allocation; reduce ingress count or increase cluster RPS")
        http = re.sub(r"(zone=xiaobai_" + category + r":\S+ rate=)\d+r/s", rf"\g<1>{rate}r/m", http)
    http = re.sub(r"(zone=xiaobai_write_ip:\S+ rate=)\d+r/s", rf"\g<1>{value('INGRESS_IP_RPS')}r/s", http)
    http = re.sub(r"(zone=xiaobai_sse_ip:\S+ rate=)\d+r/s", rf"\g<1>{value('SSE_CONNECT_IP_RPS')}r/s", http)
    http = re.sub(r'(map \$xiaobai_sse_connect \$xiaobai_retry_after \{ default )\d+; "" \d+;',
                  rf'\g<1>{value("SSE_RETRY_SECONDS")}; "" {value("QUEUE_RETRY_SECONDS")};',http)
    burst = allocation("CLUSTER_INGRESS_BURST", "INGRESS_INSTANCE_COUNT")
    server = re.sub(r" burst=\d+", f" burst={burst}" if burst else "", server)
    server = re.sub(r'(limit_conn xiaobai_sse_connections )\d+',
                    rf'\g<1>{allocation("CLUSTER_SSE_CONNECTION_LIMIT","INGRESS_INSTANCE_COUNT")}',server)
    server = re.sub(r"Retry-After \d+", f"Retry-After {value('QUEUE_RETRY_SECONDS')}", server)
    server = re.sub(r"proxy_cache_valid 200 \d+s", f"proxy_cache_valid 200 {value('ADMISSION_CACHE_SECONDS')}s", server)
    http = http.replace('/var/lib/nginx/xiaobai', os.getenv('XIAOBAI_INGRESS_CACHE_ROOT', '/var/lib/nginx/xiaobai'))
    server = server.replace('/var/lib/nginx/xiaobai-static', os.getenv('XIAOBAI_INGRESS_WAITING_ROOT', '/var/lib/nginx/xiaobai-static'))
    frontend=os.getenv('XIAOBAI_INGRESS_FRONTEND_ROOT','/var/lib/nginx/xiaobai-frontend')
    server=server.replace('/var/lib/nginx/xiaobai-frontend',frontend)
    for asset in ('index.html','studio.css','studio.js','backend.js','login.html','login.css','login.js','vendor/markdown-it.min.js'):
        server += (f'\nlocation = /updream-video-agent-ds/{asset} {{\n'
                   f'    alias {frontend}/{asset};\n'
                   '    add_header Cache-Control no-cache always;\n'
                   '    add_header Content-Security-Policy $xiaobai_frontend_csp always;\n'
                   '    add_header X-Content-Type-Options nosniff always;\n'
                   '    add_header Referrer-Policy no-referrer always;\n}\n')
    boss=os.getenv('XIAOBAI_BOS_PUBLIC_ENDPOINT','https://boss-shjd.biliapi.net').rstrip('/')
    parsed=urlsplit(boss)
    if parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.path or parsed.query or parsed.fragment or any(c in boss for c in '";\n\r'):
        raise ValueError('BOSS public endpoint must be an HTTPS origin')
    http=http.replace('https://boss-shjd.biliapi.net',boss)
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
