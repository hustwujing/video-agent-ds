"""Typed, non-secret settings shared by the Xiaobai service entry points."""

import argparse
import math
import os

# Suffix, default, minimum, maximum, description. Names are prefixed with XIAOBAI_.
GROUPS = {
    "Agent policies and script writer": (
        ("VIDEO_ANALYSIS_TASK_LIMIT", 8, 1, 64, "Maximum retained analysis tasks per conversation"),
        ("VIDEO_ANALYSIS_REVISION_LIMIT", 16, 1, 64, "Maximum retained operations per analysis task"),
        ("VIDEO_ANALYSIS_MODEL_BUDGET", 16, 4, 64, "Total reserved original model calls per analysis task; no failure refunds"),
        ("VIDEO_ANALYSIS_ARTIFACT_BYTES", 1048576, 4096, 8388608, "Maximum immutable full analysis artifact bytes"),
        ("VIDEO_ANALYSIS_QUERY_BYTES", 8192, 256, 32768, "Maximum UTF-8 bytes in one analysis follow-up question"),
        ("VIDEO_ANALYSIS_QUERY_CONTEXT_BYTES", 524288, 4096, 524288, "Maximum bytes of analysis facts and query input"),
        ("VIDEO_ANALYSIS_QUERY_RESPONSE_BYTES", 65536, 1024, 262144, "Maximum visible analysis follow-up response bytes"),
        ("VIDEO_ANALYSIS_EVIDENCE_LIMIT", 8, 1, 32, "Maximum evidence entries in one analysis follow-up answer"),
        ("VIDEO_ANALYSIS_STORAGE_SECONDS", 30, 5, 120, "Total wall-clock for one immutable analysis object transfer"),
        ("MEDIA_RESEARCH_PARALLEL_ENABLED", 1, 0, 1, "Allow only one analysis plus one independent discovery job per conversation"),
        ("MEDIA_WORKSPACE_MANIFEST_BYTES", 4194304, 1024, 8388608, "Maximum bytes in each research workspace base, result or merged manifest"),
        ("MEDIA_WORKSPACE_WRITE_LIMIT", 256, 1, 4096, "Maximum changed paths published by one research media operation"),
        ("CHILD_MODEL_STREAM_ENABLED", 1, 0, 1, "Request streaming child responses; never resend to change response protocol"),
        ("CHILD_MODEL_STREAM_EVENT_BYTES", 262144, 1024, 1048576, "Maximum bytes per child SSE line or event; total role response budget still applies"),
        ("CHILD_MODEL_STREAM_EVENT_LIMIT", 8192, 16, 65536, "Maximum child SSE data events in one response"),
        ("CHILD_PROGRESS_INTERVAL_MS", 2000, 1000, 10000, "Minimum interval between persisted child output progress events"),
        ("CHILD_PROGRESS_EVENT_LIMIT", 32, 1, 64, "Maximum output progress events per child model step"),
        ("TEMPLATE_ORIGINAL_ENABLED", 0, 0, 1, "Allow original demonstration video delivery from pinned blueprint packages"),
        ("SCRIPT_WRITER_ENABLED", 1, 0, 1, "Admit new script-writing operations; original receipts and recovery remain available when disabled"),
        ("CONVERSATION_MODEL_OVERRIDES_ENABLED", 1, 0, 1, "Allow owner-scoped conversation model choices within administrator policy"),
        ("USER_PROMPT_PROFILES_ENABLED", 1, 0, 1, "Allow new private prompt versions and selections; preserve frozen task inputs"),
        ("SCRIPT_CONFIRM_INHERIT_ENABLED", 1, 0, 1, "Allow server-verified creative confirmation inheritance; never substitutes paid approval"),
        ("AGENT_ALLOWED_MODEL_LIMIT", 16, 1, 64, "Maximum registered models per role; defaults and user choices must belong to this set"),
        ("AGENT_SETTINGS_ADMIN_LIMIT", 64, 1, 256, "Maximum explicit account IDs authorized to change global agent policy"),
        ("AGENT_PROFILE_BYTES", 65536, 1024, 262144, "Maximum UTF-8 bytes per immutable prompt body; reject overflow"),
        ("AGENT_PROFILE_VERSION_LIMIT", 256, 1, 1024, "Maximum retained private prompt versions per account, including archived versions"),
        ("AGENT_SETTINGS_PAGE_LIMIT", 32, 1, 100, "Maximum prompt versions per server-side keyset page"),
        ("AGENT_PROFILE_TRANSFER_SECONDS", 30, 1, 120, "Absolute immutable prompt transfer deadline"),
        ("CLUSTER_AGENT_PROFILE_TRANSFERS", 4, 0, 64, "Prompt transfer child processes across API instances"),
        ("SCRIPT_WRITER_TASK_LIMIT", 8, 1, 32, "Maximum script-writing tasks per conversation, including completed tasks"),
        ("SCRIPT_WRITER_SCENE_LIMIT", 128, 1, 256, "Maximum scenes in one normalized script"),
        ("SCRIPT_WRITER_CAST_LIMIT", 32, 1, 64, "Maximum script character slots"),
        ("SCRIPT_WRITER_LINE_LIMIT", 512, 1, 1024, "Maximum dialogue lines across the complete script"),
        ("SCRIPT_WRITER_FIELD_BYTES", 16384, 256, 65536, "Maximum UTF-8 bytes per script text field"),
        ("SCRIPT_WRITER_REVISION_LIMIT", 64, 1, 256, "Maximum accepted operations per script task, including deterministic edits"),
        ("SCRIPT_WRITER_REQUEST_LIMIT", 8, 1, 16, "Lifetime model steps per script task; failed reservations are not refunded"),
        ("SCRIPT_WRITER_CLARIFICATION_LIMIT", 2, 0, 3, "Maximum writer clarification rounds; only the director asks users"),
        ("SCRIPT_WRITER_STEP_SECONDS", 240, 10, 300, "Hard wall clock for one writer model request; no automatic resend"),
        ("SCRIPT_WRITER_STORAGE_SECONDS", 30, 1, 120, "Hard wall clock per immutable script object transfer"),
        ("CLUSTER_SCRIPT_PAGE_TRANSFERS", 4, 0, 64, "Screenplay page transfer processes across API instances, equally divided"),
        ("SCRIPT_PAGE_BYTES", 524288, 16384, 524288, "Maximum encoded bytes per new screenplay preview page"),
        ("SCRIPT_PAGE_ROWS", 64, 1, 256, "Maximum displayed fields per new screenplay preview page"),
        ("SCRIPT_PAGE_COUNT_LIMIT", 128, 1, 128, "Maximum pages per new immutable screenplay preview"),
        ("SCRIPT_PREVIEW_BYTES", 8388608, 524288, 8388608, "Maximum immutable screenplay preview pack bytes; originals are retained"),
        ("SCRIPT_WRITER_EXECUTION_SECONDS", 1440, 10, 4800, "Lifetime reserved writer model seconds; user waiting excluded"),
        ("SCRIPT_WRITER_TOKEN_BUDGET", 4000000, 16384, 8000000, "Lifetime conservative input-byte plus output-token reservation"),
        ("SCRIPT_WRITER_OUTPUT_TOKENS", 16384, 1024, 32768, "Maximum output tokens per writer model request"),
        ("SCRIPT_WRITER_INPUT_BYTES", 1048576, 16384, 1048576, "Maximum complete writer model request bytes"),
        ("SCRIPT_WRITER_RESPONSE_BYTES", 1048576, 65536, 2097152, "Maximum upstream writer response bytes including wire framing"),
        ("SCRIPT_WRITER_SESSION_BYTES", 4194304, 262144, 4194304, "Maximum immutable script context, response or result object bytes"),
    ),
    "Local speech recognition": (
        ("ASR_TIMEOUT_SECONDS", 90, 5, 300, "Hard wall clock for one offline ASR process; no model downloads at runtime"),
        ("ASR_MAX_DURATION_SECONDS", 600, 1, 1800, "Maximum audio duration for local transcription; reject rather than truncate"),
        ("ASR_MEMORY_BYTES", 8 * 1024**3, 512 * 1024**2, 8 * 1024**3, "Address-space ceiling for each offline ASR subprocess; validated large-v3-turbo needs 8 GiB virtual space"),
        ("ASR_CPU_THREADS", 1, 1, 4, "CPU threads per ASR subprocess; runs within existing media admission pools"),
        ("ASR_OUTPUT_BYTES", 1024**2, 65536, 4 * 1024**2, "Maximum encoded transcription output; overflow is explicit failure"),
        ("ASR_SEGMENT_LIMIT", 2000, 1, 10000, "Maximum transcription segments returned by an offline ASR process"),
        ("REFERENCE_ANALYSIS_MODEL_CALL_LIMIT", 4, 1, 4, "Maximum original model calls for one reference analysis; no implicit replay"),
        ("REFERENCE_ANALYSIS_TIMEOUT_SECONDS", 900, 60, 3600, "Reference analysis total deadline from the original job start, including ASR and all model segments"),
    ),
    "Storyboard director": (
        ("STORYBOARD_REVISION_HISTORY_LIMIT", 100, 1, 1000, "Maximum archived full storyboard revisions per plan; never discard old records at the limit"),
        ("STORYBOARD_REVISION_STATE_BYTES", 8 * 1024**2, 1024**2, 32 * 1024**2, "Maximum new plan and generation state bytes; retained plans use the hard read bound"),
        ("STORYBOARD_REVISION_HISTORY_BYTES", 128 * 1024**2, 8 * 1024**2, 1024**3, "Total archived storyboard plan-state bytes; refuse new revisions before exceeding"),
        ("STORYBOARD_TASK_LIMIT", 8, 1, 32, "Maximum storyboard tasks per conversation; includes completed tasks"),
        ("STORYBOARD_REQUEST_LIMIT", 8, 1, 16, "Lifetime model steps per storyboard; failures do not refund reservations"),
        ("STORYBOARD_CLARIFICATION_LIMIT", 2, 0, 3, "Maximum child clarification rounds; only the main director contacts users"),
        ("STORYBOARD_STEP_SECONDS", 240, 10, 300, "Hard wall clock for one child model request; no automatic resend"),
        ("STORYBOARD_STORAGE_SECONDS", 30, 1, 120, "Hard wall clock per immutable child object transfer; process killed on cancellation"),
        ("STORYBOARD_EXECUTION_SECONDS", 1440, 10, 4800, "Lifetime reserved child model wall clock per task; user waiting excluded"),
        ("STORYBOARD_TOKEN_BUDGET", 4000000, 16384, 8000000, "Lifetime conservative token reservation; input UTF-8 bytes plus output ceiling"),
        ("STORYBOARD_OUTPUT_TOKENS", 16384, 1024, 32768, "Maximum output tokens per storyboard model request"),
        ("STORYBOARD_INPUT_BYTES", 1048576, 16384, 1048576, "Maximum encoded request bytes per step; reject overflow without truncation"),
        ("STORYBOARD_RESPONSE_BYTES", 1048576, 65536, 2097152, "Maximum upstream response bytes; excludes unbounded reasoning streams"),
        ("STORYBOARD_SESSION_BYTES", 4194304, 262144, 4194304, "Maximum immutable context/result object bytes"),
    ),
    "Admission audit": (
        ("ADMISSION_AUDIT_INTERVAL_SECONDS", 86400, 60, 604800, "Successful category audit interval; report only"),
        ("ADMISSION_AUDIT_GAP_SECONDS", 5, 1, 300, "Cluster pause between category audits outside transactions"),
        ("ADMISSION_AUDIT_POLL_SECONDS", 30, 1, 300, "Identical indexer audit scheduler poll interval"),
        ("ADMISSION_AUDIT_RETRY_SECONDS", 60, 1, 3600, "Initial category failure retry delay"),
        ("ADMISSION_AUDIT_RETRY_MAX_SECONDS", 3600, 1, 86400, "Maximum exponential category retry delay"),
        ("ADMISSION_AUDIT_QUERY_MS", 2000, 100, 5000, "Maximum execution time per read-only audit SELECT"),
        ("ADMISSION_AUDIT_LEASE_SECONDS", 60, 30, 600, "Audit result publication lease; SQL session lock also excludes overlap"),
    ),
    "Maintenance bounds": (
        ("CONVERSATION_COPY_MAX_ASSETS", 10000, 1, 100000, "Maximum attachments copied atomically, in bounded SQL pages"),
        ("CONVERSATION_WORKSPACE_MAX_FILES", 10000, 1, 100000, "Maximum files in one authoritative conversation workspace"),
        ("CONVERSATION_MATERIAL_REF_LIMIT", 2000, 1, 100000, "Maximum exact material versions retained by one conversation"),
        ("CONVERSATION_DELETE_BATCH_SIZE", 500, 10, 5000, "Rows soft-deleted per conversation cleanup transaction"),
        ("GENERATION_SCOPE_TARGET_LIMIT", 100, 1, 100, "Maximum image or video targets in a plan and approval"),
        ("GENERATION_SCOPE_MAX_BYTES", 65536, 4096, 262144, "Maximum encoded generation scope projection bytes"),
        ("GENERATION_INPUT_MAX_BYTES", 65536, 1024, 262144, "Maximum immutable original generation input bytes; retained inputs use the hard read bound"),
        ("GENERATION_INPUT_STORAGE_SECONDS", 30, 5, 120, "Absolute deadline for one original generation input transfer"),
        ("APPROVAL_ACTIVE_LIMIT", 64, 1, 1000, "Pending or approved confirmations retained per conversation revision"),
    ),
    "Material library": (
        ("CLUSTER_LIBRARY_EXPORT_SLOTS", 2, 1, 64, "Cluster export execution slots; equal floor shares across media workers"),
        ("CLUSTER_LIBRARY_EXPORT_UPLOAD_SLOTS", 2, 1, 64, "Independent cluster BOSS export upload/cleanup slots; equal floor shares"),
        ("LIBRARY_EXPORT_UPLOAD_TIMEOUT_SECONDS", 3600, 30, 21600, "Hard total wall clock of one upload and full remote verification attempt"),
        ("LIBRARY_EXPORT_UPLOAD_ATTEMPTS", 5, 1, 10, "Maximum automatic attempts per export upload or cleanup phase; retain local file on failure"),
        ("LIBRARY_EXPORT_UPLOAD_RETRY_SECONDS", 30, 5, 300, "Initial persisted exponential upload retry delay, capped at one hour"),
        ("LIBRARY_EXPORT_QUEUE_LIMIT", 32, 1, 1024, "Maximum active exports plus retained local delivery copies across the cluster"),
        ("LIBRARY_EXPORT_MAX_BYTES", 20*1024**3, 1024**2, 1024**4, "Maximum original package bytes in one export; scratch reserved before execution"),
        ("LIBRARY_EXPORT_TIMEOUT_SECONDS", 3600, 30, 21600, "Hard total wall clock for one export subprocess including storage transfers"),
        ("LIBRARY_EXPORT_POLL_SECONDS", 1, 1, 300, "Visible export task center refresh interval; hidden/offline pauses"),
        ("LIBRARY_EXPORT_BATCH_SIZE", 64, 1, 128, "Maximum material IDs and versions fetched per export SQL batch"),
        ("LIBRARY_EXPORT_BATCH_PAUSE_MS", 500, 100, 5000, "Mandatory pause between export SQL batches after releasing transactions and connections"),
        ("CLUSTER_LIBRARY_UPLOAD_CONCURRENCY", 2, 0, 1024, "Concurrent material imports across API processes; equal floor shares"),
        ("LIBRARY_TOTAL_CACHE_MAX_BYTES", 200*1024**3, 1024**2, 10*1024**4, "All process material caches under this local parent, including retained dead processes; preflight budget"),
        ("LIBRARY_CACHE_MAX_BYTES", 20*1024**3, 1024**2, 1024**4, "Per-process material cache peak bytes including staging; referenced releases are never deleted to fit"),
        ("LIBRARY_MAX_ITEMS", 100000, 1, 10000000, "Current discoverable material item safety ceiling"),
        ("LIBRARY_REFERENCE_LIMIT", 1000, 1, 10000, "Maximum referenced character IDs in one material"),
        ("LIBRARY_SEARCH_DOCS_PER_ITEM", 5000, 1, 10000, "Maximum Milvus documents emitted by one material package"),
        ("LIBRARY_SEARCH_SCAN_LIMIT", 8192, 500, 16384, "Maximum physical rows scanned while rejecting obsolete Milvus versions"),
        ("LIBRARY_SEARCH_CANDIDATES", 300, 20, 5000, "Hybrid candidates passed to bounded relevance ranking"),
        ("LIBRARY_SEARCH_PAYLOAD_BYTES", 8*1024**2, 65536, 32*1024**2, "Total candidate payload bytes fetched per search after size-only recall"),
        ("LIBRARY_SEARCH_DOCUMENT_BYTES", 128*1024, 4096, 1024**2, "Maximum indexed search document payload; oversized source remains preserved"),
        ("LIBRARY_EMBEDDING_MAX_INPUTS", 0, 0, 1000000, "Cumulative approved remote embedding inputs across all models, zero disables"),
        ("LIBRARY_EMBEDDING_DIMENSIONS", 1024, 2, 3072, "Exact output dimension of the pinned embedding model"),
        ("LIBRARY_EMBEDDING_TIMEOUT_SECONDS", 2., .1, 15., "Per-batch total time for optional remote embeddings"),
        ("LIBRARY_SEMANTIC_VOCAB_LIMIT", 2048, 32, 8192, "Frozen vocabulary per shared semantic encoder"),
        ("LIBRARY_SEMANTIC_FEATURE_BYTES", 16384, 512, 65536, "Searchable field bytes per semantic training document"),
        ("LIBRARY_SEMANTIC_BATCH_SIZE", 64, 1, 128, "Rows per streaming LSA matrix block"),
        ("LIBRARY_SEMANTIC_PASSES", 3, 1, 6, "Deterministic streaming subspace iterations per baseline"),
        ("LIBRARY_SEMANTIC_STAGING_BYTES", 1024**3, 16*1024**2, 16*1024**3, "Disk budget for derived training SQLite, including indexes"),
        ("LIBRARY_SEMANTIC_MODEL_BYTES", 8*1024**2, 1024**2, 32*1024**2, "Immutable shared semantic encoder byte limit"),
        ("LIBRARY_SEMANTIC_TRAIN_SECONDS", 300, 10, 3600, "Hard wall clock for feature staging, projection computation and encoder archival"),
        ("CLUSTER_LIBRARY_SEARCH_RPS", 1000, 1, 100000, "Catalog searches per second across API and director processes"),
        ("CLUSTER_LIBRARY_SEARCH_BURST", 250, 1, 100000, "Catalog search burst tokens across API and director processes"),
        ("CLUSTER_LIBRARY_SEARCH_CONCURRENCY", 64, 1, 1024, "Concurrent catalog searches across API and director processes"),
        ("LIBRARY_SEARCH_STATE_CACHE_SECONDS", 2., .1, 30., "Per-process cache time for the SQL-fenced active Milvus collection"),
        ("LIBRARY_PATH_MAX_BYTES", 512, 64, 4096, "UTF-8 bytes per ZIP file path"),
        ("LIBRARY_DEFAULT_ADMIN", 1, 0, 1, "All authenticated users may view full upload records; never bypasses mutation ownership"),
        ("LIBRARY_UPLOAD_STALE_SECONDS", 900, 60, 86400, "Unfinished upload record is shown as interrupted after this many seconds"),
        ("LIBRARY_UPLOAD_SCAN_ROWS", 256, 16, 4096, "Upload-search candidates per request; at least page size, followed by a continuation cursor"),
        ("LIBRARY_SNAPSHOT_BATCH_SIZE", 64, 1, 128, "Exact historical material probes per snapshot database transaction"),
        ("LIBRARY_SNAPSHOT_BATCH_PAUSE_MS", 100, 50, 5000, "Pause after releasing each material snapshot batch transaction"),
        ("LIBRARY_SYNC_ENABLED", 0, 0, 1, "Use centralized material library; enable after initial import"),
        ("LIBRARY_SYNC_SECONDS", 60, 5, 86400, "Material mirror check interval in seconds"),
        ("LIBRARY_SYNC_ACTIVE_SCAN_LIMIT", 1024, 16, 8192, "Maximum recent material process reports per status request; overflow fails explicitly"),
        ("LIBRARY_STARTUP_SECONDS", 600, 30, 7200, "Maximum wait for a current Milvus alias and cache-state before process exit"),
        ("LIBRARY_SEARCH_TIMEOUT_SECONDS", 5., .1, 60., "Milvus health and user-search timeout"),
        ("LIBRARY_INDEX_OBSOLETE_SCAN_SECONDS", 60, 2, 3600, "Interval between bounded sweeps for obsolete version rows"),
        ("LIBRARY_INDEX_POLL_SECONDS", 2., .2, 300., "Material indexer standby and incremental poll interval"),
        ("LIBRARY_INDEX_ERROR_RETRY_SECONDS", 10., 1., 3600., "Material indexer retry delay after a failed cycle"),
        ("LIBRARY_INDEX_LEASE_SECONDS", 900, 60, 7200, "MySQL leader lease shared by identical material indexers"),
        ("LIBRARY_INDEX_OPERATION_SECONDS", 300, 10, 3600, "Milvus collection build/load/write timeout"),
        ("LIBRARY_INDEX_DESCRIPTOR_BYTES", 16777216, 1048576, 67108864, "Maximum immutable descriptor bytes decoded by the indexer"),
        ("LIBRARY_INDEX_BUILD_PAGE_SIZE", 500, 10, 5000, "MySQL rows read per full baseline page"),
        ("LIBRARY_INDEX_CHANGE_BATCH_SIZE", 500, 10, 5000, "MySQL change rows and item IDs processed per incremental batch"),
        ("LIBRARY_INDEX_WRITE_BATCH_SIZE", 500, 10, 5000, "Milvus documents per insert or upsert request"),
        ("LIBRARY_INDEX_AUDIT_BATCH_SIZE", 1000, 10, 10000, "Milvus documents read per checksum audit page"),
        ("LIBRARY_INDEX_RECONCILE_SECONDS", 1800, 60, 86400, "Milvus count/checksum reconciliation interval"),
        ("LIBRARY_USAGE_RECONCILE_SECONDS", 86400, 3600, 604800, "Read-only material reference invariant audit interval"),
        ("LIBRARY_INDEX_FULL_REBUILD_SECONDS", 604800, 3600, 31536000, "Maximum seconds between verified full baselines"),
        ("LIBRARY_INDEX_OLD_COLLECTION_GRACE_SECONDS", 86400, 60, 31536000, "Rollback grace before an old Milvus collection may be removed"),
        ("LIBRARY_INDEX_OLD_COLLECTION_LIMIT", 2, 0, 20, "Retired Milvus baselines retained after the grace period"),
        ("LIBRARY_INDEX_VERIFY_SAMPLES", 20, 1, 1000, "Primary-key samples checked before alias switch"),
        ("LIBRARY_INDEX_PROCESS_STALE_SECONDS", 30, 5, 3600, "Indexer heartbeat age treated as offline in status UI"),
        ("LIBRARY_PACKAGE_CACHE_TTL_SECONDS", 604800, 60, 31536000, "Inactive local package hot-cache lifetime"),
        ("LIBRARY_CACHE_CLEANUP_SECONDS", 60, 5, 86400, "Local package-cache cleanup interval"),
        ("LIBRARY_CACHE_GC_BATCH_SIZE", 100, 1, 5000, "SQLite LRU candidates examined per cache cleanup batch"),
        ("LIBRARY_USAGE_REPAIR_BATCH_SIZE", 100, 1, 5000, "Material usage invariant candidates per cycle; capped at 128; no online repairs"),
        ("LIBRARY_CACHE_HIGH_WATERMARK_PERCENT", 85, 50, 99, "Package-cache pressure cleanup start percentage"),
        ("LIBRARY_CACHE_LOW_WATERMARK_PERCENT", 70, 10, 98, "Package-cache pressure cleanup target percentage"),
        ("LIBRARY_MAX_PACKAGE_BYTES", 512*1024**2, 1024, 5*1024**3, "Maximum uploaded ZIP bytes"),
        ("LIBRARY_MAX_EXPANDED_BYTES", 2*1024**3, 1024, 20*1024**3, "Maximum uncompressed bytes per material package"),
        ("LIBRARY_ZIP_DIRECTORY_BYTES", 8*1024**2, 1024, 64*1024**2, "ZIP central directory bytes checked before parsing entries"),
        ("LIBRARY_MAX_FILES", 10000, 1, 100000, "Maximum ZIP entries per package"),
        ("LIBRARY_ITEM_JSON_BYTES", 8*1024**2, 1024, 64*1024**2, "Total JSON file bytes per material package before parsing"),
        ("LIBRARY_METADATA_BYTES", 2*1024**2, 1024, 16*1024**2, "Maximum manifest JSON bytes per item"),
        ("LIBRARY_PREVIEW_BYTES", 8*1024**2, 1024, 64*1024**2, "Maximum preview image bytes"),
    ),
    "Deployment": (
        ("API_INSTANCE_COUNT", 1, 1, 1024, "API processes in the cluster"),
        ("API_DEPLOYMENT_COUNT", 1, 1, 1024, "API service deployment units sharing the cluster process total"),
        ("INGRESS_INSTANCE_COUNT", 1, 1, 1024, "Legacy ingress deployment count; API admission uses API_INSTANCE_COUNT"),
        ("DSH_WORKER_COUNT", 3, 1, 64, "Director worker processes"),
        ("MEDIA_WORKER_COUNT", 2, 0, 64, "Identical unified media workers; every category budget uses this divisor"),
        ("MATERIAL_INDEXER_COUNT", 2, 2, 64, "Identically configured material indexer processes; one lease leader and hot standbys"),
    ),
    "API and browser": (
        ("LIST_PAGE_SIZE", 24, 1, 1000, "Default rows per browsable list page"),
        ("LIST_MAX_PAGE_SIZE", 100, 1, 1000, "Maximum requested rows per browsable list page"),
        ("BROWSER_HISTORY_CATCHUP_PAGES", 3, 1, 20, "Maximum sequential catch-up pages before resetting to the recent event window"),
        ("BROWSER_TAB_CACHE_LIMIT", 3, 1, 20, "Browser conversations retaining loaded history/run data; metadata and pending drafts remain"),
        ("BROWSER_WAITING_MESSAGE_LIMIT", 3, 1, 20, "Messages simultaneously waiting for submission in one browser page"),
        ("BROWSER_RUN_CACHE_LIMIT", 4, 1, 20, "Cached run views per browser conversation"),
        ("BROWSER_HISTORY_MAX_ITEMS", 400, 50, 5000, "Rendered recent conversation history window; older history is fetched on demand"),
        ("CLUSTER_HTTP_CONNECTION_LIMIT", 256, 1, 100000, "API HTTP transport concurrency across API processes including SSE and keepalive"),
        ("API_KEEPALIVE_SECONDS", 2, 1, 60, "Idle API HTTP keepalive timeout"),
        ("API_LISTEN_BACKLOG", 128, 16, 65535, "Kernel pending API TCP accept queue"),
        ("API_REJECTION_LOG_SECONDS", 5, 1, 300, "Aggregate pre-admission rejected-request counts per status over this interval"),
        ("CLUSTER_READ_RPS", 100, 1, 100000, "Cluster ordinary read RPS before authentication"),
        ("CLUSTER_RESOURCE_CONNECTION_LIMIT", 16, 0, 100000, "Concurrent complete resource responses including slow downloads; equal API shares"),
        ("CLUSTER_RESOURCE_RPS", 60, 1, 100000, "Cluster file/result read RPS before authentication"),
        ("CLUSTER_CONTROL_RPS", 20, 1, 100000, "Cluster cancellation and task-status RPS before authentication"),
        ("CLUSTER_WRITE_RPS", 20, 1, 100000, "Cluster miscellaneous write RPS before authentication"),
        ("CLUSTER_READ_RATE_BURST", 32, 0, 100000, "Extra immediate read/resource/control requests across API processes"),
        ("CLUSTER_API_CONTROL_RESERVED", 4, 0, 10000, "API slots exclusively reserved for cancellation and task status within reserved capacity"),
        ("API_JSON_MAX_BYTES", 1024**2, 1024, 64*1024**2, "Non-streaming request body byte limit before parsing/authentication"),
        ("API_BODY_READ_SECONDS", 15, 1, 300, "Total non-streaming body read timeout"),
        ("API_UPLOAD_SECONDS", 600, 10, 7200, "Total streaming upload body receive timeout"),
        ("CLUSTER_SSE_CONNECTION_LIMIT", 32, 1, 100000, "Cluster-wide SSE connection leases"),
        ("SSE_OWNER_CONNECTION_LIMIT", 2, 1, 100, "SSE connections per account across API instances"),
        ("SSE_CONVERSATION_CONNECTION_LIMIT", 2, 1, 100, "SSE connections per conversation across API instances"),
        ("SSE_RESERVATION_GRACE_SECONDS", 5, 1, 60, "SQL connection reservation grace beyond full SSE response lifetime; no heartbeat writes"),
        ("SSE_QUOTA_SHARDS", 8, 1, 1024, "Fixed quota shards selected from reservation token; never an instance identity"),
        ("SSE_REAP_BATCH_SIZE", 200, 1, 5000, "Expired SSE reservations reconciled per bounded transaction"),
        ("SSE_RETRY_SECONDS", 30, 5, 300, "Retry-After for SSE admission rejection"),
        ("CLUSTER_SSE_CONNECT_RPS", 10, 1, 10000, "Cluster SSE handshake RPS, divided across API processes"),
        ("SSE_CONNECT_IP_RPS", 2, 1, 100, "Legacy ingress per-IP SSE setting; no longer enforced"),
        ("BROWSER_SSE_RETRY_MS", 30000, 1000, 300000, "SSE reconnect backoff base milliseconds"),
        ("BROWSER_SSE_RETRY_MAX_MS", 120000, 1000, 600000, "Maximum SSE reconnect backoff before jitter"),
        ("BROWSER_SSE_RECONNECT_MS", 1000, 500, 10000, "Normal SSE rotation reconnect delay before jitter"),
        ("LIVE_CACHE_SECONDS", 300, 5, 3600, "Activity cache expiry; commits invalidate immediately"),
        ("LIVE_AUTH_CACHE_SECONDS", 300, 5, 3600, "Lightweight activity authentication cache lifetime"),
        ("LIVE_CACHE_LOCK_SECONDS", 15, 1, 120, "Distributed activity snapshot lock lifetime"),
        ("BROWSER_STATE_REFRESH_RETRY_MS", 1000, 500, 10000, "Activity snapshot contention initial retry delay before exponential backoff and jitter"),
        ("BROWSER_STATE_REFRESH_RETRIES", 3, 0, 5, "Short activity contention retries before ordinary queue backoff; reset only after a confirmed snapshot"),
        ("BROWSER_QUEUE_POLL_MS", 15000, 1000, 120000, "Queued conversation activity check interval"),
        ("BROWSER_IDLE_POLL_MS", 60000, 5000, 300000, "Idle conversation activity check interval"),
        ("CLUSTER_API_REQUEST_LIMIT", 0, 0, 10000, "API cluster request budget; 0 derives from submit RPS times target seconds plus reserved slots"),
        ("CLUSTER_API_RESERVED_REQUESTS", 16, 0, 10000, "API slots reserved for accepted task operations"),
        ("API_TARGET_SECONDS", 2., .05, 60., "Tolerated request duration used to derive concurrency; not an execution timeout"),
        ("CLUSTER_API_RATE_BURST", 0, 0, 100000, "Extra immediate login, register and SSE requests across the cluster; excludes read, write and submit classes"),
        ("CLUSTER_SUBMIT_RATE_BURST", 8, 0, 100000, "Extra immediate task-submission requests across the cluster; divided equally, independent of other rate classes"),
        ("CLUSTER_WRITE_RATE_BURST", 32, 0, 100000, "Extra immediate miscellaneous writes across the cluster; covers bounded upload intent/complete batches"),
        ("MAX_INPUT_FILES", 8, 1, 100, "Attachments per message or edit request"),
        ("MAX_UPLOAD_BYTES", 1024**3, 1, 5 * 1024**3, "Bytes per upload or generated artifact download"),
        ("MAX_MESSAGE_CHARS", 24000, 1, 100000, "Characters per user message"),
        ("LOGIN_SESSION_SECONDS", 43200, 60, 604800, "Lifetime of a login session"),
        ("EVENT_PAGE_BYTES", 4194304, 65536, 16777216, "Raw event payload byte budget per history or SSE page"),
        ("EVENT_PAYLOAD_BYTES", 16777216, 1048576, 67108864, "Maximum single event payload bytes read into memory"),
        ("EVENT_CONTEXT_BYTES", 16777216, 1048576, 67108864, "Total raw history context payload bytes per response"),
        ("EVENT_BATCH_SIZE", 200, 1, 1000, "Events fetched per database response"),
        ("EVENT_POLL_SECONDS", 30., .05, 60., "SSE recovery query interval"),
        ("EVENT_HEARTBEAT_SECONDS", 10, 1, 60, "SSE keepalive interval"),
        ("EVENT_RECONNECT_SECONDS", 60, 5, 120, "Maximum SSE connection age"),
        ("BROWSER_BOOTSTRAP_RETRY_MS", 30000, 1000, 300000, "Initial page admission retry base; preserve input and pause in background"),
        ("BROWSER_BOOTSTRAP_RETRY_MAX_MS", 120000, 1000, 600000, "Initial page admission maximum retry base before jitter"),
        ("BROWSER_REQUEST_TIMEOUT_MS", 15000, 100, 120000, "Message and download checks"),
        ("BROWSER_ACTION_TIMEOUT_MS", 90000, 100, 600000, "Studio action timeout"),
        ("BROWSER_ACTION_POLL_MS", 450, 50, 30000, "Studio action poll interval"),
        ("BROWSER_ACTIVITY_POLL_MS", 60000, 250, 120000, "Conversation list refresh interval"),
    ),
    "Scheduling": (
        ("DSH_PRIORITY_PICK_PERCENT", 75, 0, 100, "Chance to try priority conversations first when a local Harness slot is available"),
        ("PRIORITY_USER_CACHE_SECONDS", 120, 10, 86400, "User grade cache TTL; misses never query MySQL"),
        ("PRIORITY_ACTIVE_CACHE_SECONDS", 120, 10, 3600, "Conversation activity cache TTL renewed by fenced task heartbeats"),
        ("PRIORITY_REFRESH_SECONDS", 15, 1, 3600, "Background user grade refresh interval"),
        ("PRIORITY_REFRESH_WALL_SECONDS", 5, 1, 60, "Maximum wall clock budget per user grade refresh pass"),
        ("PRIORITY_REFRESH_BATCH_SIZE", 500, 1, 2000, "Indexed user grade rows per refresh batch"),
        ("DSH_TOOL_TIMEOUT_SECONDS", 720, 60, 7200, "Director tool bridge and native tool execution timeout"),
        ("DSH_TOOL_CORRECTION_RETRIES", 5, 0, 10, "Corrected retries per tool and director turn after side-effect-free input validation failures"),
        ("DSH_TOOL_TRANSIENT_RETRIES", 5, 0, 10, "Same-argument retries per tool and director turn after known side-effect-free transient failures"),
        ("DSH_SCRIPT_PATCH_BATCH_SIZE", 6, 1, 30, "Maximum shot script items in one atomic director plan patch"),
        ("CLUSTER_DSH_HARNESS_COUNT", 12, 1, 1024, "Native director Harness processes across the cluster"),
        ("DSH_SUPERVISOR_SECONDS", 2, 1, 30, "Shared native process health check interval"),
        ("DSH_RESTART_MAX_SECONDS", 30, 1, 120, "Maximum native restart backoff"),
        ("DSH_NOTIFICATION_SPOOL_BYTES", 67108864, 1048576, 268435456, "Disk byte budget per SDK notification subscription"),
        ("DSH_NOTIFICATION_EVENT_BYTES", 8388608, 65536, 16777216, "Maximum serialized SDK notification bytes"),
        ("DSH_SESSION_CLOSE_SECONDS", 15, 1, 120, "Session-only cancel and release timeout"),
        ("CLUSTER_GENERATION_ADMISSION_SLOTS", 4, 0, 8192, "Video generation admission threads across unified media workers"),
        ("CLUSTER_EDITING_ADMISSION_SLOTS", 4, 0, 8192, "Editing admission threads across unified media workers"),
        ("CLUSTER_GENERATION_POLL_SLOTS", 8, 0, 8192, "Video generation continuation threads across unified media workers"),
        ("CLUSTER_EDITING_POLL_SLOTS", 8, 0, 8192, "Editing continuation threads across unified media workers"),
        ("CLUSTER_IMAGE_GENERATION_ADMISSION_SLOTS", 4, 0, 1024, "Image generation admission threads across unified media workers"),
        ("CLUSTER_IMAGE_GENERATION_POLL_SLOTS", 4, 0, 1024, "Image generation continuation threads across unified media workers"),
        ("CLUSTER_IMAGE_GENERATION_CONCURRENCY", 6, 0, 1024, "Global running image generation jobs; zero suspends new execution"),
        ("CLUSTER_GENERATION_CONCURRENCY", 20, 0, 1024, "Global running video generation jobs; zero suspends new execution"),
        ("CLUSTER_DISCOVERY_ADMISSION_SLOTS", 4, 0, 1024, "Discovery admission threads across the cluster; floor shares"),
        ("CLUSTER_DISCOVERY_POLL_SLOTS", 2, 0, 1024, "Discovery continuation threads across the cluster; floor shares"),
        ("CLUSTER_DISCOVERY_CONCURRENCY", 4, 0, 1024, "Durable global running discovery job limit; zero suspends new execution"),
        ("CLUSTER_DIRECTOR_CONCURRENCY", 3, 1, 1024, "Global running director conversations"),
        ("DIRECTOR_OWNER_CONCURRENCY", 2, 1, 128, "Running director turns per account across conversations; conversation remains serial"),
        ("QUEUE_DIALOGUE_LIMIT", 90, 1, 100000, "Admitted director turns including running work"),
        ("QUEUE_GENERATION_LIMIT", 20, 1, 100000, "Admitted generation jobs"),
        ("QUEUE_IMAGE_GENERATION_LIMIT", 20, 1, 100000, "Admitted image generation jobs including running work"),
        ("QUEUE_EDITING_LIMIT", 20, 1, 100000, "Admitted editing jobs"),
        ("QUEUE_DISCOVERY_LIMIT", 20, 1, 100000, "Admitted discovery jobs including running work"),
        ("QUEUE_OWNER_LIMIT", 10, 1, 100, "Admitted tasks per account per category"),
        ("QUEUE_RETRY_SECONDS", 30, 5, 300, "Waiting room retry interval"),
        ("QUEUE_MAX_WAIT_SECONDS", 900, 30, 86400, "Maximum admitted queue wait"),
        ("QUEUE_GENERATION_MAX_WAIT_SECONDS", 1800, 30, 86400, "Maximum generation queue wait"),
        ("QUEUE_IMAGE_GENERATION_MAX_WAIT_SECONDS", 900, 30, 86400, "Maximum image generation queue wait"),
        ("QUEUE_EDITING_MAX_WAIT_SECONDS", 900, 30, 86400, "Maximum editing queue wait"),
        ("DISCOVERY_MODEL_INFLIGHT_LIMIT", 4, 1, 64, "Global unresolved discovery model requests including archived attempts"),
        ("DISCOVERY_MODEL_REQUESTS_PER_MINUTE", 12, 1, 1000, "Global discovery model submissions in the last minute"),
        ("BILI_SEARCH_TIMEOUT_SECONDS", 6, 2, 15, "Bilibili search HTTP deadline in seconds including elapsed discovery time"),
        ("BILI_SEARCH_DETAIL_ENABLED", 1, 0, 1, "Allow optional Bilibili video detail enrichment for search candidates"),
        ("DISCOVERY_TIMEOUT_SECONDS", 120, 30, 600, "Total wall-clock seconds per discovery job including capacity waits"),
        ("QUEUE_DISCOVERY_MAX_WAIT_SECONDS", 180, 30, 86400, "Maximum material discovery queue wait"),
        ("CLUSTER_DIRECT_NETWORK_SLOTS", 30, 1, 1024, "Asynchronous provider HTTP operations including downloads divided equally by media worker count"),
        ("CLUSTER_DIRECT_DNS_SLOTS", 30, 1, 1024, "Concurrent libc lookups for provider HTTP divided equally by media worker count"),
        ("CLUSTER_DIRECT_SQL_SLOTS", 8, 1, 256, "Short direct media transaction threads divided equally by media worker count"),
        ("CLUSTER_DIRECT_FILE_SLOTS", 8, 1, 256, "Direct local file and codec threads divided equally by media worker count"),
        ("CLUSTER_DIRECT_STORAGE_SLOTS", 8, 1, 256, "Direct object storage operations including verified readback divided equally by media worker count"),
        ("CLUSTER_DIRECT_VERIFY_SLOTS", 4, 1, 128, "Concurrent direct media ffprobe processes divided equally by media worker count"),
        ("CLUSTER_DIRECT_RENEW_SLOTS", 8, 1, 128, "Independent direct media lease renewal threads divided equally by media worker count"),
        ("PROVIDER_INFLIGHT_LIMIT", 30, 1, 10000, "Global pending upstream attempts including unknown submissions"),
        ("PROVIDER_REQUESTS_PER_MINUTE", 20, 1, 10000, "Global upstream submission rate"),
        ("PROVIDER_IMAGE_INFLIGHT_LIMIT", 6, 0, 10000, "Image pending requests within global provider budget; zero disables new submissions"),
        ("PROVIDER_VIDEO_INFLIGHT_LIMIT", 24, 0, 10000, "Video pending requests within global provider budget; zero disables new submissions"),
        ("PROVIDER_IMAGE_REQUESTS_PER_MINUTE", 4, 0, 10000, "Image provider submissions per minute within global rate"),
        ("PROVIDER_VIDEO_REQUESTS_PER_MINUTE", 16, 0, 10000, "Video provider submissions per minute within global rate"),
        ("PROVIDER_IMAGE_UNKNOWN_RELEASE_SECONDS", 3600, 60, 604800, "Provider image unconfirmed occupancy expires after this interval; never resubmit"),
        ("PROVIDER_VIDEO_UNKNOWN_RELEASE_SECONDS", 3600, 60, 604800, "Provider video unconfirmed occupancy expires after this interval; never resubmit"),
        ("PROVIDER_AUDIO_UNKNOWN_RELEASE_SECONDS", 3600, 60, 604800, "Provider audio unconfirmed occupancy policy"),
        ("PROVIDER_MUSIC_UNKNOWN_RELEASE_SECONDS", 3600, 60, 604800, "Provider music unconfirmed occupancy policy"),
        ("PROVIDER_TEXT_UNKNOWN_RELEASE_SECONDS", 1800, 60, 604800, "Provider text unconfirmed occupancy policy"),
        ("DISCOVERY_MODEL_UNKNOWN_RELEASE_SECONDS", 1800, 60, 604800, "Discovery model unconfirmed occupancy policy; billing evidence is retained"),
        ("CLUSTER_EXTERNAL_RECONCILE_SLOTS", 2, 0, 64, "Read-only external reconciliation threads divided equally by media worker count"),
        ("EXTERNAL_RECONCILE_POLL_SECONDS", 5, 1, 120, "Background reconciliation scheduler interval"),
        ("EXTERNAL_RECONCILE_REQUEST_SECONDS", 20, 1, 60, "Total wall clock for a single read-only provider lookup"),
        ("EXTERNAL_RECONCILE_BACKOFF_SECONDS", 300, 30, 3600, "Maximum per-request reconciliation backoff"),
        ("MEDIA_OWNER_CONCURRENCY", 1, 1, 128, "Active media jobs per account"),
        ("MEDIA_CLAIM_SCAN_LIMIT", 8, 1, 64, "Bounded scheduler candidates checked per media claim"),
        ("GENERATION_CONCURRENCY", 2, 1, 64, "Concurrent images or shots per generation task"),
        ("MEDIA_CLAIM_SECONDS", 2., .05, 30., "Media queue fallback poll interval; Redis notifications wake workers sooner"),
        ("DSH_CLAIM_SECONDS", 5., .05, 30., "Director queue fallback poll interval; Redis notifications wake workers sooner"),
        ("REDIS_CLUSTER_MODE", 0, 0, 1, "Use RedisCluster routing for native managed Redis Cluster endpoints; 0 for proxy or standalone"),
        ("REDIS_WAKE_IO_SECONDS", .2, .02, 5., "Worker wakeup Redis socket timeout"),
        ("REDIS_WAKE_STREAM_MAX", 10000, 100, 1000000, "Approximate size of each director/media wakeup stream"),
        ("REDIS_WAKE_STREAM_TTL_SECONDS", 86400, 60, 604800, "Director/media wakeup stream expiry"),
        ("DSH_CANCEL_POLL_SECONDS", .25, .05, 30., "Director cancel check interval"),
        ("MEDIA_LEASE_SECONDS", 45, 3, 600, "Media and cleanup lease lifetime"),
        ("DSH_LEASE_SECONDS", 45, 3, 600, "Conversation lease lifetime"),
        ("LEASE_HEARTBEAT_SECONDS", 10, 1, 120, "Lease renewal interval"),
        ("SANDBOX_POLL_SECONDS", 1, 1, 300, "Sandbox status poll interval"),
        ("GENERATION_POLL_SECONDS", 5, 1, 300, "Generation status poll interval"),
        ("MEDIA_RETRY_SECONDS", 6, 1, 300, "Reconciliation retry interval"),
        ("MEDIA_COLLECTION_RETRY_SECONDS", 5, 1, 300, "Result retrieval retry interval"),
        ("MEDIA_COLLECTION_RETRIES", 3, 0, 30, "Result retrieval retries"),
        ("SANDBOX_CLEANUP_POLL_SECONDS", 5, 1, 120, "Sandbox cleanup fallback poll interval; media notifications wake workers sooner"),
        ("SANDBOX_UNKNOWN_RELEASE_SECONDS", 3600, 60, 86400, "Unknown sandbox allocation local occupancy deadline; at least requested TTL plus request timeout"),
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
        ("VIDEO_REVIEW_TIMEOUT_SECONDS", 120, 1, 3600, "Video review total deadline from original job start, including preprocessing"),
        ("VIDEO_REVIEW_MAX_OUTPUT_TOKENS", 8192, 16, 32768, "Video review structured output token budget"),
        ("VISION_STREAM_ENABLED", 1, 0, 1, "Request streaming vision signals; otherwise queue and inference remain unknown"),
        ("VISION_MAX_OUTPUT_TOKENS", 2048, 16, 8192, "Vision output token budget including provider reasoning when applicable"),
        ("VISION_MAX_RESPONSE_BYTES", 2*1024**2, 65536, 16*1024**2, "Maximum cumulative vision response stream bytes including metadata and reasoning"),
        ("VISION_MAX_EVENT_BYTES", 64*1024, 1024, 1024**2, "Maximum single vision SSE event or line bytes"),
        ("VISION_PROGRESS_LOG_SECONDS", 30, 5, 300, "Vision stream progress log interval; never writes SQL per token"),
        ("VISION_REVIEW_BATCH_LIMIT", 16, 1, 100, "Maximum validated image references declared in a review batch"),
        ("VISION_TIMEOUT_SECONDS", 600, 1, 3600, "Host image recognition connection/read timeout"),
        ("VISION_CONNECT_RETRIES", 2, 0, 5, "Fresh connection retries before any vision request bytes are sent"),
        ("SANDBOX_CAPACITY", 12, 1, 1000, "Global number of admitted sandboxes"),
        ("SANDBOX_TASK_SECONDS", 420, 15, 7200, "Sandbox task execution limit"),
        ("SANDBOX_TTL_BUFFER_SECONDS", 240, 30, 3600, "Sandbox TTL beyond execution limit"),
        ("SANDBOX_PREPARATION_SECONDS", 180, 30, 1800, "Wall-clock limit for allocation, capability checks and runtime staging"),
        ("SANDBOX_PREPARATION_RETRIES", 1, 0, 5, "Fresh-sandbox retries after timeout or retryable preparation failure before model execution"),
        ("SANDBOX_AGENT_RETRIES", 5, 0, 10, "Same-execution model retries after a side-effect-free sandbox failure"),
        ("SANDBOX_SDK_KEEPALIVE_SECONDS", 3, 0, 300, "Maximum idle time for sandbox SDK pooled connections"),
        ("SANDBOX_PROVIDER_REQUEST_TIMEOUT_SECONDS", 60, 5, 300, "Per-request timeout for the sandbox provider SDK"),
        ("SANDBOX_MAX_INPUT_FILES", 32, 1, 1000, "Distinct selected files per sandbox task"),
        ("SANDBOX_MAX_UPDATES", 1000, 1, 10000, "Follow-up revisions accepted by one sandbox task"),
        ("SANDBOX_MAX_INPUT_BYTES", 2 * 1024**3, 1, 10 * 1024**3, "Total bytes of staged attachments"),
        ("SANDBOX_CODE_TIMEOUT_SECONDS", 90, 1, 3600, "Time per script in the agent sandbox"),
        ("SANDBOX_DSH_TIMEOUT_SECONDS", 265, 1, 3600, "Sandbox DeepSeek request timeout"),
        ("SANDBOX_REQUEST_BUDGET", 200, 1, 10000, "Model calls per sandbox task"),
        ("SANDBOX_TOKEN_BUDGET", 3000000, 1, 100000000, "Tokens per sandbox task"),
        ("SANDBOX_EVENT_BYTES", 2 * 1024**2, 65536, 16 * 1024**2, "Bytes per execution journal"),
        ("GATEWAY_MAX_REQUEST_BYTES", 8 * 1024**2, 1024, 64 * 1024**2, "Bytes per model request"),
        ("GATEWAY_CONNECT_SECONDS", 8, 1, 60, "Gateway upstream connection timeout"),
        ("GATEWAY_INSTANCE_COUNT", 1, 1, 64, "Identical gateway instances dividing cluster ingress capacity"),
        ("GATEWAY_INFLIGHT_LIMIT", 24, 1, 4096, "Cluster paid model requests including unknown outcomes"),
        ("GATEWAY_ENTRY_LIMIT", 32, 1, 4096, "Cluster gateway HTTP admission before authentication and body reads"),
        ("GATEWAY_BODY_SECONDS", 15, 1, 120, "Total gateway request body deadline"),
        ("GATEWAY_TOTAL_SECONDS", 240, 1, 3600, "Total upstream model response wall clock including stream delivery"),
        ("GATEWAY_MAX_RESPONSE_BYTES", 16 * 1024**2, 1024, 64 * 1024**2, "Maximum complete upstream model response bytes"),
        ("GATEWAY_DEEPSEEK_UNKNOWN_RELEASE_SECONDS", 1800, 60, 86400, "DeepSeek unknown local occupancy deadline"),
        ("GATEWAY_CLAUDE_UNKNOWN_RELEASE_SECONDS", 1800, 60, 86400, "Claude unknown local occupancy deadline"),
        ("GATEWAY_CODEX_UNKNOWN_RELEASE_SECONDS", 1800, 60, 86400, "Codex unknown local occupancy deadline"),
        ("GATEWAY_READ_SECONDS", 240, 1, 3600, "Gateway upstream read timeout"),
        ("SANDBOX_GATEWAY_TIMEOUT_SECONDS", 260, 1, 3600, "Sandbox to gateway request timeout"),
        ("GATEWAY_MAX_OUTPUT_TOKENS", 32768, 1, 1000000, "Maximum reserved output tokens per request"),
        ("GATEWAY_DEFAULT_OUTPUT_TOKENS", 16384, 1, 1000000, "Output tokens when omitted by the client"),
        ("GATEWAY_DEEPSEEK_OUTPUT_TOKENS", 8192, 1, 1000000, "DeepSeek output cap in sandbox"),
        ("GATEWAY_CACHE_READ_PERCENT", 10, 0, 100, "Budget percentage for cached input"),
        ("GATEWAY_CACHE_WRITE_PERCENT", 125, 0, 500, "Budget percentage for cache writes"),
        ("DSH_PROXY_ENTRY_LIMIT", 32, 1, 4096, "Director relay connections across all configured Harness processes"),
        ("DSH_PROXY_BODY_SECONDS", 15, 1, 120, "Director model HTTP headers and body total timeout"),
        ("DSH_PROXY_TOTAL_SECONDS", 240, 1, 3600, "Director model absolute request deadline including streaming"),
        ("DSH_WORKING_MEMORY_REFRESH_SECONDS", 15, 1, 60, "Director committed context refresh budget before each model request"),
        ("DSH_PROXY_MAX_RESPONSE_BYTES", 16 * 1024**2, 1024, 64 * 1024**2, "Director model response byte limit"),
        ("DSH_MODEL_INFLIGHT_LIMIT", 24, 1, 4096, "Cluster director model occupancy including unknown requests"),
        ("DSH_MODEL_REQUEST_LIMIT", 200, 1, 1000, "Maximum paid model attempts per consumed director input"),
        ("DSH_MODEL_UNKNOWN_RELEASE_SECONDS", 1800, 60, 86400, "Director DeepSeek unknown local occupancy deadline"),
        ("DSH_PROXY_MAX_REQUEST_BYTES", 16 * 1024**2, 1024, 64 * 1024**2, "Bytes per director model request"),
        ("DSH_PROXY_CONNECT_SECONDS", 8, 1, 60, "Director model connection timeout"),
        ("DSH_PROXY_READ_SECONDS", 240, 1, 3600, "Director model read timeout"),
        ("DSH_PROXY_WRITE_SECONDS", 45, 1, 3600, "Director model write timeout"),
    ),
    "Database and storage": (
        ("STORAGE_REQUIRE_DATA_DISK", 1, 0, 1, "Require runtime data on a node-local non-root filesystem"),
        ("STORAGE_MIN_FREE_BYTES", 1024**3, 1024**2, 1024**4, "Disk free space reserved beyond estimated operation peak"),
        ("INGRESS_LOG_ROTATE_SECONDS", 5, 1, 60, "Project Nginx log size check interval in the API service supervisor"),
        ("LOG_MAX_BYTES", 4*1024**2, 65536, 1024**3, "Bytes per rotating stdout/stderr log file per service unit"),
        ("LOG_BACKUP_COUNT", 3, 1, 30, "Rotated stdout/stderr log copies per unit"),
        ("CLUSTER_API_DB_CONNECTION_LIMIT", 16, 1, 10000, "API SQL connections across API processes; does not include workers or subprocesses"),
        ("CLUSTER_API_DB_CONTROL_RESERVED", 2, 0, 10000, "API SQL connections reserved for cancellation and task status"),
        ("CLI_MAX_OUTPUT_BYTES", 16*1024**2, 65536, 128*1024**2, "Combined stdout/stderr capture budget for trusted task CLI processes"),
        ("DB_CONNECT_TIMEOUT", 5, 1, 120, "MySQL connection timeout"),
        ("DB_READ_TIMEOUT", 8, 1, 600, "MySQL read timeout"),
        ("DB_WRITE_TIMEOUT", 8, 1, 600, "MySQL write timeout"),
        ("DB_MAINTENANCE_LEASE_SECONDS", 120, 30, 3600, "Cluster database maintenance barrier lease"),
        ("DB_MAINTENANCE_HEARTBEAT_SECONDS", 10, 1, 300, "Cluster database maintenance barrier renewal interval"),
        ("DB_MAINTENANCE_DRAIN_SECONDS", 60, 1, 600, "Maximum wait for existing database clients to drain"),
        ("DOWNLOAD_URL_TTL_SECONDS", 900, 10, 604800, "Signed download URL lifetime"),
        ("OBJECT_STREAM_CHUNK_BYTES", 1024 * 1024, 4096, 16 * 1024**2, "Bytes per streamed object chunk"),
        ("OBJECT_TRANSFER_CONCURRENCY", 2, 1, 64, "BOSS transfer concurrency"),
        ("OBJECT_TRANSFER_IO_QUEUE", 4, 1, 128, "Buffered BOSS transfer chunks"),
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
    if 2 * heartbeat >= duration:
        raise ValueError("The lease must exceed twice XIAOBAI_LEASE_HEARTBEAT_SECONDS")
    return duration, heartbeat


def share(total, count):
    if count < 1:
        raise ValueError("Service deployment count must be positive")
    return total // count


def allocation(total_name, count_name):
    return share(value(total_name), value(count_name))


def direct_slots():
    """Process shares. Do not assign the remainder to individual workers."""
    count = value('MEDIA_WORKER_COUNT')
    return {kind: value('CLUSTER_DIRECT_' + kind.upper() + '_SLOTS') // count if count else 0
            for kind in ('network', 'dns', 'sql', 'file', 'storage', 'verify', 'renew')}


_DIRECT_CATEGORIES = {'image': 'image_generation', 'video': 'generation'}


def validate_direct_slots(*, roles=()):
    slots = direct_slots()
    for kind, amount in slots.items():
        if not amount:
            raise ValueError('XIAOBAI_CLUSTER_DIRECT_' + kind.upper() + '_SLOTS must cover media workers')
    if slots['dns'] < slots['network']:
        raise ValueError('Direct DNS slots must cover direct network concurrency')
    for key in ('CLUSTER_EXTERNAL_RECONCILE_SLOTS', 'PROVIDER_INFLIGHT_LIMIT'):
        if value(key) < value('MEDIA_WORKER_COUNT'):
            raise ValueError('XIAOBAI_' + key + ' must cover all direct media workers')
    for role in sorted(set(roles)):
        category = _DIRECT_CATEGORIES[role]
        if not media_slots(category)[1]:
            raise ValueError('XIAOBAI_CLUSTER_' + category.upper() + '_POLL_SLOTS must cover media workers')
    return slots


def direct_sales_enabled(role):
    # A retired or suspended route can still serve existing original requests.
    category = _DIRECT_CATEGORIES[role]
    provider = 'PROVIDER_' + role.upper()
    return bool(not os.getenv('XIAOBAI_MEDIA_RECOVERY_ONLY') and value('MEDIA_WORKER_COUNT')
                and all(media_slots(category))
                and value('CLUSTER_' + category.upper() + '_CONCURRENCY')
                and value(provider + '_INFLIGHT_LIMIT') and value(provider + '_REQUESTS_PER_MINUTE'))


def media_slots(role):
    prefixes = {
        'image_generation': 'CLUSTER_IMAGE_GENERATION',
        'generation': 'CLUSTER_GENERATION',
        'editing': 'CLUSTER_EDITING',
        'discovery': 'CLUSTER_DISCOVERY',
    }
    if role not in prefixes:
        raise ValueError('Invalid media worker role')
    return tuple(allocation(prefixes[role] + suffix, 'MEDIA_WORKER_COUNT')
                 for suffix in ('_ADMISSION_SLOTS', '_POLL_SLOTS'))


def api_capacity():
    total = value('CLUSTER_API_REQUEST_LIMIT')
    if not total:
        total = math.ceil(value('CLUSTER_SUBMIT_RPS') * value('API_TARGET_SECONDS')) + value('CLUSTER_API_RESERVED_REQUESTS')
    return share(total, value('API_INSTANCE_COUNT'))


def validate():
    if value('STORYBOARD_REVISION_HISTORY_BYTES') < value('STORYBOARD_REVISION_STATE_BYTES'):
        raise ValueError('Storyboard history byte budget must cover one archived state')
    if value('REFERENCE_ANALYSIS_TIMEOUT_SECONDS') < (value('ASR_TIMEOUT_SECONDS')
            + value('REFERENCE_ANALYSIS_MODEL_CALL_LIMIT') * value('VIDEO_REVIEW_TIMEOUT_SECONDS') + 120):
        raise ValueError('Reference analysis deadline must cover ASR, model segments and preprocessing')
    if value('DSH_TOOL_TIMEOUT_SECONDS') <= (value('STORYBOARD_STEP_SECONDS')
                                            + 3 * value('STORYBOARD_STORAGE_SECONDS') + 150):
        raise ValueError('Director tool timeout must cover storyboard preparation, model, storage and publication')
    if value('STORYBOARD_EXECUTION_SECONDS') < value('STORYBOARD_STEP_SECONDS'):
        raise ValueError('Storyboard lifetime must cover one model step')
    if value('STORYBOARD_TOKEN_BUDGET') < value('STORYBOARD_OUTPUT_TOKENS'):
        raise ValueError('Storyboard lifetime token budget must cover one output reservation')
    if value('STORYBOARD_SESSION_BYTES') < 2 * value('STORYBOARD_INPUT_BYTES') + value('STORYBOARD_RESPONSE_BYTES'):
        raise ValueError('Storyboard object bound must cover session, messages and response')
    if value('DSH_TOOL_TIMEOUT_SECONDS') <= (value('SCRIPT_WRITER_STEP_SECONDS')
            + 3 * value('SCRIPT_WRITER_STORAGE_SECONDS') + 150):
        raise ValueError('Director tool timeout must cover writer model, storage and publication')
    if value('SCRIPT_WRITER_EXECUTION_SECONDS') < value('SCRIPT_WRITER_STEP_SECONDS'):
        raise ValueError('Writer lifetime must cover one model step')
    if value('SCRIPT_WRITER_TOKEN_BUDGET') < value('SCRIPT_WRITER_OUTPUT_TOKENS'):
        raise ValueError('Writer lifetime token budget must cover one output reservation')
    if value('SCRIPT_WRITER_SESSION_BYTES') < (2 * value('SCRIPT_WRITER_INPUT_BYTES')
            + value('SCRIPT_WRITER_RESPONSE_BYTES')):
        raise ValueError('Writer object bound must cover session, messages and response')
    if value('ADMISSION_AUDIT_RETRY_MAX_SECONDS') < value('ADMISSION_AUDIT_RETRY_SECONDS'):
        raise ValueError('Admission audit retry maximum must cover initial delay')
    if value('ADMISSION_AUDIT_LEASE_SECONDS') <= 2*value('ADMISSION_AUDIT_QUERY_MS')/1000 + 10:
        raise ValueError('Admission audit lease must cover two SELECTs and publication margin')
    if value('MEDIA_WORKER_COUNT') and value('CLUSTER_LIBRARY_EXPORT_SLOTS') < value('MEDIA_WORKER_COUNT'):
        raise ValueError('Export slots must provide at least one slot per media worker')
    if value('MEDIA_WORKER_COUNT') and value('CLUSTER_LIBRARY_EXPORT_UPLOAD_SLOTS') < value('MEDIA_WORKER_COUNT'):
        raise ValueError('Export upload slots must cover media worker replicas')
    if value('LIBRARY_EXPORT_QUEUE_LIMIT') < value('CLUSTER_LIBRARY_EXPORT_SLOTS'):
        raise ValueError('Export queue must cover export execution slots')
    activity_interval = max(value(name) for name in ('LEASE_HEARTBEAT_SECONDS','GENERATION_POLL_SECONDS',
        'SANDBOX_POLL_SECONDS','MEDIA_RETRY_SECONDS','MEDIA_COLLECTION_RETRY_SECONDS',
        'QUEUE_RETRY_SECONDS','SANDBOX_CLEANUP_RETRY_SECONDS','SANDBOX_CLEANUP_POLL_SECONDS'))
    if value('PRIORITY_ACTIVE_CACHE_SECONDS') <= 2 * activity_interval:
        raise ValueError('Activity cache TTL must exceed two heartbeat/poll/cleanup intervals')
    if value('PRIORITY_USER_CACHE_SECONDS') <= value('PRIORITY_REFRESH_SECONDS') + 2 * value('PRIORITY_REFRESH_WALL_SECONDS'):
        raise ValueError('User priority cache TTL must cover refresh interval and bounded passes')
    for name in OPTIONS:
        value(name)
    for kind in ('IMAGE','VIDEO','AUDIO','MUSIC','TEXT'):
        release = value('PROVIDER_'+kind+'_UNKNOWN_RELEASE_SECONDS')
        if kind in ('IMAGE', 'VIDEO') and release <= value('TRANSFER_SECONDS'):
            raise ValueError('Provider ' + kind + ' unknown release interval must exceed XIAOBAI_TRANSFER_SECONDS')
        if release <= value('EXTERNAL_RECONCILE_REQUEST_SECONDS')+10:
            raise ValueError('Provider unknown release interval must exceed the bounded lookup claim')
    if value('GATEWAY_ENTRY_LIMIT')//value('GATEWAY_INSTANCE_COUNT')<1:
        raise ValueError('Every gateway instance must receive at least one admission slot')
    for harness in ('DEEPSEEK','CLAUDE','CODEX'):
        if value('GATEWAY_'+harness+'_UNKNOWN_RELEASE_SECONDS')<=value('GATEWAY_TOTAL_SECONDS')+12:
            raise ValueError('Unknown model release must exceed transport and settlement deadlines')
    for suffix in ('INFLIGHT_LIMIT','REQUESTS_PER_MINUTE'):
        if value('PROVIDER_IMAGE_'+suffix)+value('PROVIDER_VIDEO_'+suffix)>value('PROVIDER_'+suffix):
            raise ValueError('Provider domain budgets must fit within the global '+suffix)
    lease_settings("media_jobs")
    lease_settings("conversations")
    if value("CLUSTER_API_REQUEST_LIMIT") and value("CLUSTER_API_RESERVED_REQUESTS") >= value("CLUSTER_API_REQUEST_LIMIT"):
        raise ValueError("Reserved API capacity must be smaller than cluster request capacity")
    if api_capacity() <= allocation('CLUSTER_API_RESERVED_REQUESTS', 'API_INSTANCE_COUNT'):
        raise ValueError('API budget must provide at least one ordinary slot per process')
    if value('REDIS_CLUSTER_MODE') and not os.getenv('XIAOBAI_REDIS_URL','').startswith(('redis://','rediss://')):
        raise ValueError('Native Redis Cluster requires a redis:// or rediss:// URL')
    if value('LIST_PAGE_SIZE')>value('LIST_MAX_PAGE_SIZE'):
        raise ValueError('Default list page size must fit within maximum page size')
    if allocation('API_INSTANCE_COUNT','API_DEPLOYMENT_COUNT')<1:
        raise ValueError('API process total must allocate at least one worker to every API deployment')
    if value('LIBRARY_CACHE_LOW_WATERMARK_PERCENT')>=value('LIBRARY_CACHE_HIGH_WATERMARK_PERCENT'):
        raise ValueError('Material cache low watermark must be below high watermark')
    if value('DSH_NOTIFICATION_EVENT_BYTES')+8>value('DSH_NOTIFICATION_SPOOL_BYTES'):
        raise ValueError('Notification spool must fit one maximum event plus its frame')
    if value('EVENT_PAGE_BYTES')>value('EVENT_PAYLOAD_BYTES'):
        raise ValueError('Event page budget must not exceed the individual payload limit')
    if value('LIBRARY_INDEX_LEASE_SECONDS')<=value('LIBRARY_INDEX_OPERATION_SECONDS'):
        raise ValueError('Material index lease must exceed one Milvus operation timeout')
    if allocation('CLUSTER_HTTP_CONNECTION_LIMIT','API_INSTANCE_COUNT') < api_capacity()+allocation('CLUSTER_SSE_CONNECTION_LIMIT','API_INSTANCE_COUNT'):
        raise ValueError('API HTTP transport budget must cover API requests plus SSE connections')
    if allocation('CLUSTER_API_CONTROL_RESERVED','API_INSTANCE_COUNT') > allocation('CLUSTER_API_RESERVED_REQUESTS','API_INSTANCE_COUNT'):
        raise ValueError('Control reserve must fit within the API reserved slots')
    if allocation('CLUSTER_API_DB_CONNECTION_LIMIT','API_INSTANCE_COUNT') <= allocation('CLUSTER_API_DB_CONTROL_RESERVED','API_INSTANCE_COUNT'):
        raise ValueError('API SQL budget must leave at least one ordinary connection per process')
    if value('BROWSER_BOOTSTRAP_RETRY_MS')>value('BROWSER_BOOTSTRAP_RETRY_MAX_MS'):
        raise ValueError('Bootstrap retry maximum must cover base interval')
    if value('BROWSER_SSE_RETRY_MS')>value('BROWSER_SSE_RETRY_MAX_MS'):
        raise ValueError('SSE retry maximum must cover its base interval')
    if value('BROWSER_SSE_RETRY_MS')<value('SSE_RETRY_SECONDS')*1000:
        raise ValueError('Browser SSE backoff must cover server Retry-After')
    if value('CLUSTER_SSE_CONNECTION_LIMIT')<value('API_INSTANCE_COUNT'):
        raise ValueError('SSE connection budget must cover API process count')
    if value('CLUSTER_SSE_CONNECTION_LIMIT')<value('SSE_QUOTA_SHARDS'):
        raise ValueError('SSE quota shards cannot exceed the cluster connection budget')
    if value('DSH_TOOL_TIMEOUT_SECONDS')<=value('VISION_TIMEOUT_SECONDS')+value('DOCUMENT_TIMEOUT_SECONDS'):
        raise ValueError('Director tool timeout must cover document preprocessing and vision timeout')
    if allocation('DSH_PROXY_ENTRY_LIMIT','CLUSTER_DSH_HARNESS_COUNT')<1:
        raise ValueError('Director model connection budget must cover Harness count')
    harnesses = allocation('CLUSTER_DSH_HARNESS_COUNT','DSH_WORKER_COUNT')
    director_slots = allocation('CLUSTER_DIRECTOR_CONCURRENCY','DSH_WORKER_COUNT')
    if harnesses < 1:
        raise ValueError('XIAOBAI_CLUSTER_DSH_HARNESS_COUNT must cover XIAOBAI_DSH_WORKER_COUNT')
    if director_slots < 1:
        raise ValueError('XIAOBAI_CLUSTER_DIRECTOR_CONCURRENCY must cover XIAOBAI_DSH_WORKER_COUNT')
    if allocation('DSH_PROXY_ENTRY_LIMIT','CLUSTER_DSH_HARNESS_COUNT') < (director_slots+harnesses-1)//harnesses:
        raise ValueError('Director relay entry budget must cover allocated native session concurrency')
    if value('DSH_MODEL_UNKNOWN_RELEASE_SECONDS')<=value('DSH_PROXY_TOTAL_SECONDS')+15:
        raise ValueError('Director model unknown deadline must cover request and settlement')
    if value('DSH_WORKING_MEMORY_REFRESH_SECONDS')>=value('DSH_PROXY_TOTAL_SECONDS'):
        raise ValueError('Director context refresh budget must be below model request deadline')
    if value('DB_MAINTENANCE_LEASE_SECONDS')<=2*value('DB_MAINTENANCE_HEARTBEAT_SECONDS'):
        raise ValueError('Database maintenance lease must exceed two heartbeat intervals')
    from .agent_policy import validate_environment
    validate_environment()
    from .catalog_embeddings import profile
    profile()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--example", action="store_true")
    mode.add_argument("--get", nargs="+", choices=OPTIONS)
    args = parser.parse_args()
    if args.example:
        lines=[]
        for group, entries in GROUPS.items():
            lines.append(f"# {group}")
            for name, default, minimum, maximum, description in entries:
                lines.extend([f"# {description} ({minimum}–{maximum})",f"XIAOBAI_{name}={default}"])
            lines.append('')
        print('\n'.join(lines).rstrip())
    else:
        validate()
        if args.get:
            for name in args.get:
                print(value(name))
        else:
            print(f"Validated {len(OPTIONS)} runtime settings")


if __name__ == "__main__":
    main()
