"""Typed, non-secret settings shared by the Xiaobai service entry points."""

import argparse
import math
import os

# Suffix, default, minimum, maximum, description. Names are prefixed with XIAOBAI_.
GROUPS = {
    "Material library": (
        ("LIBRARY_DEFAULT_ADMIN", 1, 0, 1, "All authenticated users may view full upload records; never bypasses mutation ownership"),
        ("LIBRARY_UPLOAD_STALE_SECONDS", 900, 60, 86400, "Unfinished upload record is shown as interrupted after this many seconds"),
        ("LIBRARY_SYNC_ENABLED", 0, 0, 1, "Use centralized material library; enable after initial import"),
        ("LIBRARY_SYNC_SECONDS", 60, 5, 86400, "Material mirror check interval in seconds"),
        ("LIBRARY_MAX_PACKAGE_BYTES", 512*1024**2, 1024, 5*1024**3, "Maximum uploaded ZIP bytes"),
        ("LIBRARY_MAX_EXPANDED_BYTES", 2*1024**3, 1024, 20*1024**3, "Maximum uncompressed bytes per material package"),
        ("LIBRARY_MAX_RELEASE_BYTES", 8*1024**3, 1024, 100*1024**3, "Maximum uncompressed bytes per full library revision"),
        ("LIBRARY_MAX_FILES", 10000, 1, 100000, "Maximum ZIP entries per package"),
        ("LIBRARY_METADATA_BYTES", 2*1024**2, 1024, 16*1024**2, "Maximum manifest JSON bytes per item"),
        ("LIBRARY_PREVIEW_BYTES", 8*1024**2, 1024, 64*1024**2, "Maximum preview image bytes"),
    ),
    "Deployment": (
        ("API_INSTANCE_COUNT", 1, 1, 1024, "API processes in the cluster"),
        ("INGRESS_INSTANCE_COUNT", 1, 1, 1024, "Legacy ingress deployment count; API admission uses API_INSTANCE_COUNT"),
        ("DSH_WORKER_COUNT", 3, 0, 64, "Director worker processes"),
        ("EDIT_WORKER_COUNT", 2, 0, 64, "Editing worker processes"),
        ("GENERATION_WORKER_COUNT", 2, 0, 64, "Generation worker processes"),
    ),
    "API and browser": (
        ("CLUSTER_SSE_CONNECTION_LIMIT", 32, 1, 100000, "Cluster-wide SSE connection leases"),
        ("SSE_OWNER_CONNECTION_LIMIT", 2, 1, 100, "SSE connections per account across API instances"),
        ("SSE_CONVERSATION_CONNECTION_LIMIT", 1, 1, 100, "SSE connections per conversation across API instances"),
        ("SSE_LEASE_SECONDS", 45, 3, 300, "SSE connection lease lifetime"),
        ("SSE_RENEW_SECONDS", 10, 1, 60, "SSE connection lease renewal interval"),
        ("SSE_RETRY_SECONDS", 30, 5, 300, "Retry-After for SSE admission rejection"),
        ("CLUSTER_SSE_CONNECT_RPS", 10, 1, 10000, "Cluster SSE handshake RPS, divided across API processes"),
        ("SSE_CONNECT_IP_RPS", 2, 1, 100, "Legacy ingress per-IP SSE setting; no longer enforced"),
        ("BROWSER_SSE_RETRY_MS", 30000, 1000, 300000, "SSE reconnect backoff base milliseconds"),
        ("BROWSER_SSE_RETRY_MAX_MS", 120000, 1000, 600000, "Maximum SSE reconnect backoff before jitter"),
        ("BROWSER_SSE_RECONNECT_MS", 1000, 500, 10000, "Normal SSE rotation reconnect delay before jitter"),
        ("LIVE_CACHE_SECONDS", 300, 5, 3600, "Activity cache expiry; commits invalidate immediately"),
        ("LIVE_AUTH_CACHE_SECONDS", 300, 5, 3600, "Lightweight activity authentication cache lifetime"),
        ("LIVE_CACHE_LOCK_SECONDS", 15, 1, 120, "Distributed activity snapshot lock lifetime"),
        ("BROWSER_QUEUE_POLL_MS", 15000, 1000, 120000, "Queued conversation activity check interval"),
        ("BROWSER_IDLE_POLL_MS", 60000, 5000, 300000, "Idle conversation activity check interval"),
        ("CLUSTER_API_REQUEST_LIMIT", 0, 0, 10000, "API cluster request budget; 0 derives from submit RPS times target seconds plus reserved slots"),
        ("CLUSTER_API_RESERVED_REQUESTS", 16, 0, 10000, "API slots reserved for accepted task operations"),
        ("API_TARGET_SECONDS", 2., .05, 60., "Tolerated request duration used to derive concurrency; not an execution timeout"),
        ("CLUSTER_API_RATE_BURST", 0, 0, 100000, "Extra immediate requests per API rate class across the cluster; 0 smooths requests"),
        ("MAX_INPUT_FILES", 8, 1, 100, "Attachments per message or edit request"),
        ("MAX_UPLOAD_BYTES", 1024**3, 1, 5 * 1024**3, "Bytes per uploaded file"),
        ("MAX_MESSAGE_CHARS", 24000, 1, 100000, "Characters per user message"),
        ("LOGIN_SESSION_SECONDS", 43200, 60, 604800, "Lifetime of a login session"),
        ("EVENT_BATCH_SIZE", 200, 1, 1000, "Events fetched per database response"),
        ("EVENT_POLL_SECONDS", 30., .05, 60., "SSE recovery query interval"),
        ("EVENT_HEARTBEAT_SECONDS", 10, 1, 60, "SSE keepalive interval"),
        ("EVENT_RECONNECT_SECONDS", 60, 5, 120, "Maximum SSE connection age"),
        ("BROWSER_REQUEST_TIMEOUT_MS", 15000, 100, 120000, "Message and download checks"),
        ("BROWSER_ACTION_TIMEOUT_MS", 90000, 100, 600000, "Studio action timeout"),
        ("BROWSER_ACTION_POLL_MS", 450, 50, 30000, "Studio action poll interval"),
        ("BROWSER_ACTIVITY_POLL_MS", 60000, 250, 120000, "Conversation list refresh interval"),
    ),
    "Scheduling": (
        ("DSH_TOOL_TIMEOUT_SECONDS", 720, 60, 7200, "Director tool bridge and native tool execution timeout"),
        ("CLUSTER_DSH_HARNESS_COUNT", 3, 1, 1024, "Native director Harness processes across the cluster"),
        ("DSH_SUPERVISOR_SECONDS", 2, 1, 30, "Shared native process health check interval"),
        ("DSH_RESTART_MAX_SECONDS", 30, 1, 120, "Maximum native restart backoff"),
        ("DSH_SESSION_CLOSE_SECONDS", 15, 1, 120, "Session-only cancel and release timeout"),
        ("CLUSTER_MEDIA_ADMISSION_SLOTS", 4, 0, 8192, "Admission threads per media role across the cluster"),
        ("CLUSTER_MEDIA_POLL_SLOTS", 8, 0, 8192, "Observation threads per media role across the cluster"),
        ("CLUSTER_DIRECTOR_CONCURRENCY", 3, 1, 1024, "Global running director conversations"),
        ("DIRECTOR_OWNER_CONCURRENCY", 2, 1, 128, "Running director turns per account across conversations; conversation remains serial"),
        ("QUEUE_DIALOGUE_LIMIT", 90, 1, 100000, "Admitted director turns including running work"),
        ("QUEUE_GENERATION_LIMIT", 20, 1, 100000, "Admitted generation jobs"),
        ("QUEUE_EDITING_LIMIT", 20, 1, 100000, "Admitted editing jobs"),
        ("QUEUE_OWNER_LIMIT", 2, 1, 100, "Admitted tasks per account per category"),
        ("QUEUE_RETRY_SECONDS", 30, 5, 300, "Waiting room retry interval"),
        ("QUEUE_MAX_WAIT_SECONDS", 900, 30, 86400, "Maximum admitted queue wait"),
        ("QUEUE_GENERATION_MAX_WAIT_SECONDS", 1800, 30, 86400, "Maximum generation queue wait"),
        ("QUEUE_EDITING_MAX_WAIT_SECONDS", 900, 30, 86400, "Maximum editing queue wait"),
        ("PROVIDER_INFLIGHT_LIMIT", 8, 1, 10000, "Global pending upstream attempts including unknown submissions"),
        ("PROVIDER_REQUESTS_PER_MINUTE", 20, 1, 10000, "Global upstream submission rate"),
        ("MEDIA_ADMISSION_SLOTS", 2, 0, 128, "Legacy local admission cap; cluster allocation also applies"),
        ("MEDIA_POLL_SLOTS", 4, 0, 128, "Legacy local observation cap; cluster allocation also applies"),
        ("MEDIA_OWNER_CONCURRENCY", 1, 1, 128, "Active media jobs per account"),
        ("GENERATION_CONCURRENCY", 2, 1, 64, "Concurrent shots per generation task"),
        ("MEDIA_CLAIM_SECONDS", .25, .05, 30., "Idle media queue poll interval"),
        ("DSH_CLAIM_SECONDS", .5, .05, 30., "Idle director queue poll interval"),
        ("REDIS_WAKE_IO_SECONDS", .2, .02, 5., "Director wakeup Redis socket timeout"),
        ("REDIS_WAKE_STREAM_MAX", 10000, 100, 1000000, "Approximate Redis director wakeup stream size"),
        ("REDIS_WAKE_STREAM_TTL_SECONDS", 86400, 60, 604800, "Redis director wakeup stream expiry"),
        ("DSH_CANCEL_POLL_SECONDS", .25, .05, 30., "Director cancel check interval"),
        ("MEDIA_LEASE_SECONDS", 45, 3, 600, "Media and cleanup lease lifetime"),
        ("DSH_LEASE_SECONDS", 45, 3, 600, "Conversation lease lifetime"),
        ("LEASE_HEARTBEAT_SECONDS", 10, 1, 120, "Lease renewal interval"),
        ("SANDBOX_POLL_SECONDS", 1, 1, 300, "Sandbox status poll interval"),
        ("GENERATION_POLL_SECONDS", 5, 1, 300, "Generation status poll interval"),
        ("MEDIA_RETRY_SECONDS", 6, 1, 300, "Reconciliation retry interval"),
        ("MEDIA_COLLECTION_RETRY_SECONDS", 5, 1, 300, "Result retrieval retry interval"),
        ("MEDIA_COLLECTION_RETRIES", 3, 0, 30, "Result retrieval retries"),
        ("SANDBOX_CLEANUP_POLL_SECONDS", 1, 1, 120, "Cleanup queue poll interval"),
        ("SANDBOX_CLEANUP_RETRY_SECONDS", 30, 1, 600, "Sandbox deletion retry interval"),
    ),
    "API rates and legacy ingress": (
        ("CLUSTER_ENTRY_RPS", 20, 1, 100000, "Legacy homepage ingress rate; no longer enforced"),
        ("CLUSTER_LOGIN_RPS", 10, 1, 100000, "Cluster login RPS, divided across API processes"),
        ("CLUSTER_REGISTER_RPS", 2, 1, 100000, "Cluster registration RPS, divided across API processes"),
        ("CLUSTER_SUBMIT_RPS", 10, 1, 100000, "Cluster task submission RPS, divided across API processes"),
        ("CLUSTER_INGRESS_BURST", 20, 1, 100000, "Legacy Nginx burst setting; no longer enforced"),
        ("INGRESS_IP_RPS", 2, 1, 1000, "Legacy ingress per-IP write rate; no longer enforced"),
        ("ADMISSION_CACHE_SECONDS", 5, 1, 60, "Public capacity cache lifetime"),
    ),
    "Sandbox and model gateway": (
        ("VISION_TIMEOUT_SECONDS", 600, 1, 3600, "Host image recognition connection/read timeout"),
        ("SANDBOX_CAPACITY", 12, 1, 1000, "Global number of admitted sandboxes"),
        ("SANDBOX_TASK_SECONDS", 420, 15, 7200, "Sandbox task execution limit"),
        ("SANDBOX_TTL_BUFFER_SECONDS", 240, 30, 3600, "Sandbox TTL beyond execution limit"),
        ("SANDBOX_ALLOCATION_GRACE_SECONDS", 90, 1, 900, "Additional allocation reconciliation window"),
        ("SANDBOX_MAX_INPUT_BYTES", 2 * 1024**3, 1, 10 * 1024**3, "Total bytes of staged attachments"),
        ("SANDBOX_CODE_TIMEOUT_SECONDS", 90, 1, 3600, "Time per script in the agent sandbox"),
        ("SANDBOX_DSH_TIMEOUT_SECONDS", 130, 1, 3600, "Sandbox DeepSeek request timeout"),
        ("SANDBOX_REQUEST_BUDGET", 70, 1, 10000, "Model calls per sandbox task"),
        ("SANDBOX_TOKEN_BUDGET", 450000, 1, 100000000, "Tokens per sandbox task"),
        ("SANDBOX_EVENT_BYTES", 2 * 1024**2, 65536, 16 * 1024**2, "Bytes per execution journal"),
        ("GATEWAY_MAX_REQUEST_BYTES", 8 * 1024**2, 1024, 64 * 1024**2, "Bytes per model request"),
        ("GATEWAY_CONNECT_SECONDS", 8, 1, 60, "Gateway upstream connection timeout"),
        ("GATEWAY_READ_SECONDS", 120, 1, 3600, "Gateway upstream read timeout"),
        ("SANDBOX_GATEWAY_TIMEOUT_SECONDS", 125, 1, 3600, "Sandbox to gateway request timeout"),
        ("GATEWAY_MAX_OUTPUT_TOKENS", 32768, 1, 1000000, "Maximum reserved output tokens per request"),
        ("GATEWAY_DEFAULT_OUTPUT_TOKENS", 16384, 1, 1000000, "Output tokens when omitted by the client"),
        ("GATEWAY_DEEPSEEK_OUTPUT_TOKENS", 8192, 1, 1000000, "DeepSeek output cap in sandbox"),
        ("GATEWAY_CACHE_READ_PERCENT", 10, 0, 100, "Budget percentage for cached input"),
        ("GATEWAY_CACHE_WRITE_PERCENT", 125, 0, 500, "Budget percentage for cache writes"),
        ("DSH_PROXY_MAX_REQUEST_BYTES", 16 * 1024**2, 1024, 64 * 1024**2, "Bytes per director model request"),
        ("DSH_PROXY_CONNECT_SECONDS", 8, 1, 60, "Director model connection timeout"),
        ("DSH_PROXY_READ_SECONDS", 180, 1, 3600, "Director model read timeout"),
        ("DSH_PROXY_WRITE_SECONDS", 45, 1, 3600, "Director model write timeout"),
        ("DSH_PROXY_POOL_SECONDS", 5, 1, 300, "Director model connection pool timeout"),
    ),
    "Database and storage": (
        ("DB_CONNECT_TIMEOUT", 5, 1, 120, "MySQL connection timeout"),
        ("DB_READ_TIMEOUT", 8, 1, 600, "MySQL read timeout"),
        ("DB_WRITE_TIMEOUT", 8, 1, 600, "MySQL write timeout"),
        ("UPLOAD_URL_TTL_SECONDS", 900, 10, 604800, "Signed upload URL lifetime"),
        ("DOWNLOAD_URL_TTL_SECONDS", 900, 10, 604800, "Signed download URL lifetime"),
        ("OBJECT_STREAM_CHUNK_BYTES", 1024 * 1024, 4096, 16 * 1024**2, "Bytes per streamed object chunk"),
        ("OBJECT_TRANSFER_CONCURRENCY", 2, 1, 64, "S3 transfer concurrency"),
        ("OBJECT_TRANSFER_IO_QUEUE", 4, 1, 128, "Buffered S3 transfer chunks"),
        ("BOS_CONNECT_TIMEOUT", 5, 1, 120, "BOSS connection timeout"),
        ("BOS_READ_TIMEOUT", 30, 1, 600, "BOSS read timeout"),
        ("BOS_RETRIES", 2, 0, 10, "BOSS retries"),
        ("TRANSFER_SECONDS", 115, 1, 7200, "External file transfer deadline"),
        ("TRANSFER_SOCKET_SECONDS", 15, 1, 600, "Socket timeout for external transfers"),
        ("TRANSFER_MAX_REDIRECTS", 4, 0, 20, "Redirects allowed during a download"),
        ("DOCUMENT_TEXT_BYTES", 64 * 1024**2, 1024, 256 * 1024**2, "Parsed document output limit"),
        ("DOCUMENT_PREVIEW_BYTES", 2 * 1024**2, 1024, 32 * 1024**2, "Document preview output limit"),
        ("DOCUMENT_TIMEOUT_SECONDS", 55, 1, 600, "Document parser deadline"),
        ("HEIF_TIMEOUT_SECONDS", 30, 1, 600, "HEIF preview deadline"),
    ),
}

OPTIONS = {entry[0]: entry[1:4] for entries in GROUPS.values() for entry in entries}


def value(name):
    default, minimum, maximum = OPTIONS[name]
    key = f"XIAOBAI_{name}"
    raw = os.environ.get(key)
    if raw is None:
        return default
    try:
        parsed = type(default)(raw)
    except ValueError:
        raise ValueError(f"{key} must be a {type(default).__name__}") from None
    if not math.isfinite(parsed) or not minimum <= parsed <= maximum:
        raise ValueError(f"{key} must be between {minimum} and {maximum}")
    return parsed


def lease_settings(table):
    duration = value("MEDIA_LEASE_SECONDS" if table == "media_jobs" else "DSH_LEASE_SECONDS")
    heartbeat = value("LEASE_HEARTBEAT_SECONDS")
    if heartbeat >= duration:
        raise ValueError("XIAOBAI_LEASE_HEARTBEAT_SECONDS must be shorter than the lease")
    return duration, heartbeat


def share(total, count):
    if count < 1:
        raise ValueError("Service deployment count must be positive")
    return total // count


def allocation(total_name, count_name):
    return share(value(total_name), value(count_name))


def media_slots(role):
    count = "GENERATION_WORKER_COUNT" if role == "generation" else "EDIT_WORKER_COUNT"
    return tuple(allocation(cluster, count) for cluster in (
        "CLUSTER_MEDIA_ADMISSION_SLOTS", "CLUSTER_MEDIA_POLL_SLOTS"))


def api_capacity():
    total = value('CLUSTER_API_REQUEST_LIMIT')
    if not total:
        total = math.ceil(value('CLUSTER_SUBMIT_RPS') * value('API_TARGET_SECONDS')) + value('CLUSTER_API_RESERVED_REQUESTS')
    return share(total, value('API_INSTANCE_COUNT'))


def validate():
    for name in OPTIONS:
        value(name)
    lease_settings("media_jobs")
    lease_settings("conversations")
    if value("CLUSTER_API_REQUEST_LIMIT") and value("CLUSTER_API_RESERVED_REQUESTS") >= value("CLUSTER_API_REQUEST_LIMIT"):
        raise ValueError("Reserved API capacity must be smaller than cluster request capacity")
    if api_capacity() <= allocation('CLUSTER_API_RESERVED_REQUESTS', 'API_INSTANCE_COUNT'):
        raise ValueError('API budget must provide at least one ordinary slot per process')
    if value('DSH_WORKER_COUNT') > value('CLUSTER_DSH_HARNESS_COUNT'):
        raise ValueError('Cluster Harness count must be at least the director worker deployment count')
    if value('SSE_RENEW_SECONDS')*2>=value('SSE_LEASE_SECONDS'):
        raise ValueError('SSE lease must exceed twice the renewal interval')
    if value('BROWSER_SSE_RETRY_MS')>value('BROWSER_SSE_RETRY_MAX_MS'):
        raise ValueError('SSE retry maximum must cover its base interval')
    if value('BROWSER_SSE_RETRY_MS')<value('SSE_RETRY_SECONDS')*1000:
        raise ValueError('Browser SSE backoff must cover server Retry-After')
    if value('CLUSTER_SSE_CONNECTION_LIMIT')<value('API_INSTANCE_COUNT'):
        raise ValueError('SSE connection budget must cover API process count')
    if value('DSH_TOOL_TIMEOUT_SECONDS')<=value('VISION_TIMEOUT_SECONDS')+value('DOCUMENT_TIMEOUT_SECONDS'):
        raise ValueError('Director tool timeout must cover document preprocessing and vision timeout')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--example", action="store_true")
    mode.add_argument("--get", nargs="+", choices=OPTIONS)
    args = parser.parse_args()
    if args.example:
        for group, entries in GROUPS.items():
            print(f"# {group}")
            for name, default, minimum, maximum, description in entries:
                print(f"# {description} ({minimum}–{maximum})\nXIAOBAI_{name}={default}")
            print()
    else:
        validate()
        if args.get:
            for name in args.get:
                print(value(name))
        else:
            print(f"Validated {len(OPTIONS)} runtime settings")


if __name__ == "__main__":
    main()
