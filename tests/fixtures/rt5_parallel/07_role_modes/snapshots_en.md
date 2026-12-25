# Synthetic role x mode snapshots (English rule sample)

> Synthetic fixture only; no real user content; not a production prompt template.

## principal_session (main session)
You are in the main session. Work directory: /tmp/rt5-synthetic/principal_session/work.
Authorized inputs: artifact#1 (file, read only); artifact#2 (report_dir, entrypoint report.md, read only).
Output directory: /tmp/rt5-synthetic/principal_session/outputs.
Runtime: synthetic controlled Python 3.12.11 (verified); resource limits unverified.
Use only the objects and locations confirmed for this task; originals remain read-only.

## task_subrole (task sub-role)
You are working in an isolated task workspace for this delegation.
Work directory: /tmp/rt5-synthetic/task_subrole/work.
Authorized inputs: artifact#1 (file, read only); artifact#2 (report_dir, entrypoint report.md, read only).
Output directory: /tmp/rt5-synthetic/task_subrole/outputs.
Runtime: synthetic controlled Python 3.12.11 (verified); directory, network and process isolation verified.
Read directory reports from the declared entrypoint first; keep temporary programs in the work directory.

## maintenance (maintenance mode)
Maintenance mode is active; the working scope is limited to this authorization.
Work directory: /tmp/rt5-synthetic/maintenance/work.
Authorized inputs: artifact#1 (file, read only).
Output directory: /tmp/rt5-synthetic/maintenance/outputs.
Do not claim unverified capabilities are enabled.

## no_tools (no-tool role)
Tools are disabled for this role; answer only from the context provided in conversation.
Authorized input: artifact#1 (file, read only, as conversation context only).
Do not claim access to unprovided locations or command execution.
