# Sandbox task protocol v2

`edit_context` returns transfer references in `inputs`, planning-only `metadata`,
verified capabilities and an explicit contract. Host paths in media fields become
`{ref: ...}` objects. Legacy execution tips and an implicit OUTPUT_PATH are removed.
The sandbox receives `inputs`, `capabilities` and `delivery`; planning metadata is
not silently copied into its execution context.

Each selected input is `{ref, role?}`. References are scoped:

- `workspace:relative/path`: a file in the submitting conversation's frozen workspace.
- `asset:32-character-id`: an attachment owned by the same conversation.
- `material:relative/path`: a file confined to the task's pinned material revision.

The host resolves selected references before allocation and stages immutable bytes
with SHA-256, `input_ref`, `roles`, `name`, `media_type`, size and `local_path`.
The sandbox checks every input's size/digest before the model runs. Multiple roles
may refer to one file. `SANDBOX_MAX_INPUT_FILES` defaults to 32 unique files per
task, independently of the per-message attachment limit; the existing total-byte
budget still applies. No instance-specific configuration is introduced.

New `run_sandbox_task` calls must explicitly declare:

- `input_mode=selected` with a nonempty selection, or `none` for work needing no input.
- `result_mode=files` with nonempty `expected_artifacts`, or `text` for final prose.

Legacy `upload_ids` and `workspace_paths` are accepted as scoped input selectors.
New submissions without a complete v2 contract are rejected before queue admission.
Task updates may add references and explicitly change the delivery contract; update
idempotency and execution-revision fencing continue to apply.

Write delivery files through `edit_kit.artifact_path(name)`. Finish with
`edit_kit.finish_task('completed', summary='...')`. For text tasks summary contains
the final answer. Missing dependencies require `finish_task('blocked', summary=...,
missing_inputs=[...])`. No unrelated media, silent track or placeholder may replace
a missing required input. Declared deviations or missing inputs cannot accompany a
completed receipt.

The host independently checks the receipt and every promised filename before
publishing. An absent/invalid receipt, missing file, missing final text, or undeclared
file in text mode cannot become success. A blocked result carries
`task_status=blocked` and `missing_inputs`; the existing database/UI terminal status
remains `failed`, with an explicit `sandbox_task_blocked` or `sandbox_input_missing`
error, so old clients continue to handle terminal tasks correctly.

Already-persisted v1 executions keep v1 receipt compatibility. Old completed
conversations and their historical results are not rewritten or replayed. This is
protocol validation, not semantic proof of artifact quality; models still need to
check the actual work and honor user constraints.

Verification: `python -m unittest discover -s tests -p 'test_*.py'` and
`PYTHONPATH=. python tests/check_task_contract.py` (configured test database).
The SQL check uses one uncommitted transaction and deletes its fixtures before
commit, keeping them invisible to production workers. Live sandbox cases and a
restart recovery probe use isolated test conversations.
