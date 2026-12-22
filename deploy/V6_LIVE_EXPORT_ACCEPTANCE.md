# V6 live material export acceptance

Both live selectors persist the original request identity before submission. Run these cases only in the formal verification phase, after development and independent review.

## Default full-library run

`RM-EXPORT-LIVE-002` uses `tests/run_real_material_exports.py --scope all --output <new-private-report>`. Keep the suite exclusive in the unified runner. Provide `XIAOBAI_RUN_REAL_MATERIAL_EXPORT=1`, a local MySQL provisioning credential in `MYSQL_ROOT_PASSWORD`, managed BOSS configuration, Playwright and Chromium paths. The machine requires Redis, Nginx and a private data filesystem. Supply a new output and omit suite-level service log arguments. A previous failure never authorizes a replay.

The launcher starts a fresh interpreter with an allowlist of environment variables. It provisions a disposable MySQL schema and a random runtime account with DML access in that schema and the normal trigger-reader procedure. Only provisioning uses administrative credentials. Separate loopback Redis, API, export scheduler and Nginx processes use their own data files, ports and budgets. Nginx checks a rendering of the current source with the isolated upstream. Library search synchronization is off. No production media, SQL rows, service ports, credential files or caches are inputs. There is no production configuration change or service restart.

The runner reserves four private files under `.data/export-acceptance/<execution-id>/` before launching the suite. Both collectors use API, media, Nginx and Redis logs from this session. A mismatch, reused file, incomplete receipt or missing original stage prevents acceptance. The runner independently checks the execution ID and service logs plus the final SQL teardown receipt.

The fixture publishes seven generated BOSS packages including one updated blueprint, with six current entries spanning four types and both shared packages. It uses the application publishing path, two items per export page, one packing slot, one cleanup slot and an 8 MiB source cap. The immutable expected snapshot includes titles, IDs, versions, lengths and digests. The all request sends an empty ID list. The browser reloads the existing job, follows its 307 and hashes its own native download. It aborts any additional export POST. A successful case establishes complete selection on this library only. It makes no claim about production data volume, export speed or concurrent user capacity.

The random BOSS namespace beneath `XIAOBAI_BOS_PREFIX/verification/export-<execution-id>` is reserved for the fixture. Each source intent precedes its upload. Cleanup checks the archived original SQL job and transfer, account, revoked credential, source inventory and remote byte hashes before any deletion. Only the seven exact generated objects and one owned archive are eligible. The suite records the inventory and individual deletion intents, performs a single DELETE per key and requires HEAD 404 per object. Never delete by prefix. Stop temporary services, drop the disposable SQL account and drop the isolated schema after success. Private logs, snapshots and receipts stay on disk.

On errors, retain the private inventory and residual objects and schema for investigation. Normal exception unwinding removes the runtime account. After an abrupt kill use the execution directory and database intent to confirm the exact schema, account, remaining processes, job and object references. Reconcile each remote write or delete using the original receipt and object identity. Stop if provenance is uncertain. Never replay an unknown operation or fall back to the deployed library.

Only an explicit `--scope all --deployed-library` targets the deployed full library. This opt-in path requires the original deployed service logs and production size preflight. The default manifest excludes this path. The existing `RM-EXPORT-LIVE-001` selected entry continues to use the deployment and two original jobs. Deployed source objects and successful archives are never eligible for test resource deletion.

## Owned requests and recovery

`tests/run_real_material_exports.py` creates one exclusive `<output>.owned` directory on the required data disk. Directory mode is 0700; JSON snapshots are exclusive 0600 files, at most 32 transitions and 128 KiB each. Creation fsyncs the original file and its parent directory. Registration credentials are saved before registration. The returned original session, owner, and export body/request key are saved before the first export POST. An unconfirmed response is not retried. A known accepted request is replayed once with its identical key/body solely to verify the existing idempotency contract.

Selected scope owns exactly two jobs: the Python submission and one real browser submission. All scope owns exactly one. The browser reads credentials only through the private IPC file. Its request-only interception durably saves the actual UI request before continuing that exact request; it does not replace responses, rewrite request keys, or submit an alternative request. The accepted job is persisted before subsequent browser checks. Missing/unknown browser receipts retain the entire fixture. Credentials, cookies, cookie hashes and signed URLs are not emitted to stdout, telemetry or reports.

Cleanup requires business verification and successful preservation of the business report and raw service log interval. It uses the original export control lock, then the original account and at most three owner-index job rows (two expected plus overflow sentinel), then at most two unique transfer rows. Extra jobs, mismatched original request hashes, mixed archived/active state, active leases, non-completed jobs, unverified transfers, local pending data, or transfer leases all retain the fixture. It never consumes a global cleanup queue or deletes another owner's rows.

The original session alone is logged out through the existing HTTP endpoint, followed by an actual GET with the saved original cookie which must return 401. The endpoint physically deletes its SQL session row; recovery treats absence of that exact original token row as revoked, checks original ownership when a row remains, and still verifies 401. A lost logout response can therefore resume without another export or another credential. A committed archive followed by journal failure is reconciled by the exact account/job/transfer rows and the revoked original session, rather than by trusting an in-memory `cleanup_complete` flag. Mixed state is rejected. Job and account soft deletion occurs in one short transaction after rechecking all guards. The immutable transfer receipts and original request fields remain.

If a business assertion fails, cleanup retains the account and jobs. An evidence failure before cleanup also retains them. If final evidence persistence fails after an already committed archive, the original rows determine the result; no rollback, recreation or new export is attempted. Original business exceptions take precedence over secondary report failures. This is a controlled recovery contract, not an automatic live resubmission command.

## Resource bounds

API calls have a 60-second **total** Linux main-thread deadline covering connection, headers and body, not only an idle socket timeout; response bytes are limited to 2 MiB and requests to 64 KiB. No background request thread or retry is created. Download verification has an 1800-second total deadline and reads at most the configured original-byte cap plus 512 MiB ZIP allowance. Original archive members cannot exceed the exact immutable package size. Version checks use batches of 64 with the configured export pause outside transactions (normally 500 ms).

The browser still performs the original real UI click and actual download. A fixed exec wrapper sets `RLIMIT_FSIZE` before Node/Chromium starts, so descendants cannot write any individual file above the same archive bound. Browser downloads use the private data-disk directory; the post-download size/hash check remains independent. The browser process group is bounded to 300 seconds and 256 KiB combined subprocess output. API/BOSS reads remain sequential. Both GET and HEAD delivery checks and full BOSS SHA verification are preserved.

Preflight reads only the exact global release-state row, not all versions or packages. It rejects all-export admission before registration when current item count exceeds `LIBRARY_MAX_ITEMS`. It reserves conservative free-space headroom of six archive caps plus bounded per-item overhead. This is a local resource bound, not a claim that the full library fits its configured export cap. If the service finds original bytes above its cap, the original failure and fixture are retained. Existing package content is never regenerated.

The read-only production preflight observed 3175 current items at revision 3431 and `LIBRARY_MAX_ITEMS=2000`; that all-export run was therefore blocked before any submission. Configuration and the new limit regression are documented separately in [V6 material export limit](V6_MATERIAL_EXPORT_LIMIT.md). Recheck the deployed count/configuration before running. No package download or export was performed for this metadata preflight.

## Evidence and tests

A deployed-library entry requires `--process-log api=PATH`, `media=PATH`, `dsh=PATH`, and `gateway=PATH`; 4–24 distinct files are allowed. The capture stores raw appended bytes, offsets, original hashes and source roles before cleanup. It records the end boundary as `before_original_fixture_cleanup`; cleanup is observed by the local component hook. All collected observations remain available, including unrelated errors requiring separate attribution. It does not label arbitrary shared-role errors as expected.

Each successful worker attempt records the start and committed result of packing, including its private object verification.
The attempt identifier uses a truncated SHA-256 of the lease. Raw leases, object references and owners are excluded.
A committed write may include a cancellation or expiry decision. Both original SQL rows and verified download bytes must pass separately.
The acceptance process captures the exact packing pair per original job before cleanup and the runner independently checks the original log line hashes.
Missing, duplicated or mixed attempts prevent a pass. Logging failures cannot invoke another finish or trigger transfer retries.

A second capture preserves the original logout verification. Only these two selectors expect exactly one
completed GET of the export list returning 401 with session_not_found. Both server IDs from that same
response must match the API log, the original account must be archived and the job cleanup confirmed.
Any other rejection still requires investigation. Direct component operations and the browser are checked
through the observed tools. Only the outer runner combines the business receipt with independent process review.

One new real dependency selector is provided for manifest registration:

- Suite: `tests/check_live_export_contract.py`
- Selector: `LiveExportContract.test_original_exports_are_bounded_durable_and_cleanup_exact`
- Public ID: `RM-V6-LIVE-EXPORT-CONTRACT-001` (root registers it; the private validation used temporary ID `RM-LIVE-EXPORT-CONTRACT-001`).
- `POLICY` is a literal. Six exact fixture observations cover two actual HTTP 503 responses, two actual lost responses, and two actual evidence write failures. Each is bound to its own injection point, measured result/call-count assertion and subsequent recovery/retention assertions. Other errors are not allowed.
- Dependencies: disposable MySQL database, private Redis, local HTTP server, actual original authentication/logout functions and export submission SQL. Transfer terminal rows are explicitly controlled fixtures; no BOSS upload, export packing, cloud browser or paid model is exercised.

Final independent runner result: business and process passed, 24 actual tool events, six exact expected error observations. Evidence is in `.data/source-migration/v6-live-export-preflight/final-contract-recovery/`: `process.json`, raw process log, `actual-query-plans.json`, and exact `owned-database-created.json` / `owned-database-dropped.json`. The earlier failing reentry run remains in `final-contract-reviewed/`; it exposed the physical-delete session contract and is not overwritten. The earlier pre-review result remains separately available.

Twelve actual MySQL EXPLAIN statements cover both one-job and two-job cleanup shapes. Account and session lookups use unique keys; transfer lookups use the unique job key (one/two rows); job updates use PRIMARY range (one/two rows). Exact archive readback also uses forced PRIMARY bounds and original IDs, with actual const/range plans rather than the small-fixture optimizer's former unrelated-index scan. Owner job inspection uses `idx_export_owner` and streams at most three rows. Plans are estimates; executed rowcounts and real state assertions are separate evidence, not EXPLAIN ANALYZE claims. No product SQL or production schema was changed.

Ordinary local tests in `tests/test_material_export_journal.py` cover durable immutable/private identity files, rejected browser ownership, pre-POST directory-sync failure, original exception priority, business/process separation, trickled headers/body total deadlines, and actual inherited kernel write bounds. The separate `tests/test_export_session.py` checks routing, configuration isolation, private session ownership, manifests and teardown locally.

```bash
PYTHONPATH=.:tests:dsh-worker:edit-worker .venv/bin/python -m unittest tests.test_material_export_journal -v
# In the explicitly owned isolated MySQL/Redis environment only:
PYTHONPATH=.:tests:dsh-worker:edit-worker .venv/bin/python tests/check_live_export_contract.py LiveExportContract.test_original_exports_are_bounded_durable_and_cleanup_exact -v
```

## Live launch after deployment

Run selected and all serially, each with a new exclusive output path and full private runner stdout preservation. Preserve and inspect any original failure before starting the other scope. Do not automatically rerun on timeout, unknown submission, capacity rejection, download failure or incomplete cleanup. Selected uses two jobs and four full client reads. Isolated all uses one job and three full client reads plus a teardown integrity check. An explicitly requested deployed all uses one job and two full client reads. These operations consume object-store and API bandwidth. No model calls are involved.

A private prepared launcher must bind the exact deployed source, actual role-log files, unique output, free-space/configuration preflight and case policy. The private preparation is not evidence that the live cases ran. Record the independent verdict for each scope after the deployed check.

## Shared ingress for live clients

The first selected check at 2c0e30d registered the fixture and stopped on session_missing before
any export intent. The direct backend URL was outside the cookie path. Its original evidence
and owner are retained. Python, Chromium, download checks and original logout now use the same
XIAOBAI_REAL_FRONTEND prefix, defaulting to the loopback Nginx deployment. No cookie path is widened.
A local HTTP regression verifies a cookie scoped to a subdirectory. The current full-library size
and service budget are recorded in [V6 material export limit](V6_MATERIAL_EXPORT_LIMIT.md).

Each original cleanup probe checks a verified transfer's exact host prefix, byte count and SHA
against the remote reference. Only after SQL reports done does it perform the real host HEAD.
The manifest requires exactly one stored_file_missing HTTP 404 for each owned job, scoped to
the original or browser probe. An unexpected object, error code, job, count or phase still fails.
The 8c94d02 selected run's two undeclared errors remain failed in the original record.

## Full archive diagnostics

A full public GET requires HTTP 200. The runner validates the committed size against the configured ZIP budget before opening the connection. It reads sequentially with the original 1,800 second deadline, up to the expected length plus one overflow byte. On overflow the observed count includes only that sentinel. Short reads and overflow report expected and observed byte counts. A SHA-256 mismatch is reported separately only after exact length verification. The initial download, package bytes and browser receipt use the same length-first comparison. Diagnostics omit signed URLs, cookies, contents and full digests.

An independent range read can establish the present integrity of an original object. It cannot reconstruct the earlier GET or satisfy the full GET, process evidence and cleanup checks. Keep the original failure and fixture. Exercise the loopback HTTP regression in `tests/test_material_export_journal.py` before deploying this CLI-only change. There are no changes to application requests, database, Redis, workers, ingress or service capacity.
