# Colleague App Integration

`cleanupapprovals.py` is the reusable cleanup engine. The colleague app should own authentication, job scheduling, persistence, operator access, and S3. The engine should continue to work with local file paths so it remains easy to test and is not coupled to one cloud account.

## Recommended job flow

1. The app starts a report job with a configured Pipefy board and saved-report ID from `board_reports.json`.
2. A worker creates a private temporary directory and runs the engine in read-only mode.
3. The worker calculates the CSV SHA-256, uploads the candidate CSV to S3, and stores the object key, version ID, hash, board ID, report ID, row count, timestamps, and job status in the app database.
4. The UI lets an authorised operator download and approve that exact object version.
5. The apply worker downloads the approved version to a new temporary file, verifies its SHA-256, and passes it to `--from-report`.
6. The update CSV is uploaded as a separate immutable object and linked to the job as its audit result.

The report and mutation remain separate jobs. Never regenerate the candidate report as part of apply: the approved CSV is the mutation allowlist.

## Process interface

Generate candidates:

```bash
python3 cleanupapprovals.py \
  --pipe-id 305709782 \
  --pipe-report-id 301092669 \
  --output /tmp/ziflow-cleanup/candidates.csv
```

Apply the exact approved file:

```bash
python3 cleanupapprovals.py \
  --from-report /tmp/ziflow-cleanup/approved-candidates.csv \
  --apply \
  --yes \
  --output /tmp/ziflow-cleanup/updates.csv
```

Both commands emit line-oriented progress suitable for a paper-trail terminal. A non-zero process exit is a failed job. The apply CSV is still authoritative for per-row outcomes because partial failures are possible.

Required worker environment:

```text
PIPEFY_TOKEN=...
ZIFLOW_TOKEN=...
```

Keep both values in the colleague app's secret manager. Do not put them in the database, S3 metadata, command arguments, logs, or the repository.

## Suggested S3 contract

Use a private, versioned bucket with encryption, public access blocked, and lifecycle retention agreed with the operations team. A predictable key structure is:

```text
ziflow-review-cleanup/{environment}/{pipe_id}/{job_id}/candidates.csv
ziflow-review-cleanup/{environment}/{pipe_id}/{job_id}/updates.csv
```

Recommended object metadata or database fields:

| Field | Purpose |
|---|---|
| `job_id` | Stable app job identifier |
| `pipe_id` | Board selected by the operator |
| `pipe_report_id` | Saved report used for the export |
| `sha256` | Integrity check before apply |
| `row_count` | Confirmation shown to the operator |
| `generated_at` | Candidate creation timestamp |
| `approved_by` / `approved_at` | Audit trail for mutation authority |
| `s3_version_id` | Locks apply to an immutable object version |

Store the SHA-256 in the app database as well as object metadata. At apply time, compare the downloaded bytes against the database value and reject any mismatch.

## S3 adapter boundary

S3 upload/download should be implemented in the colleague app, not in `cleanupapprovals.py`:

```python
candidate_path = run_report_job(pipe_id, pipe_report_id)
candidate_ref = storage.put(candidate_path, immutable=True)

approved_path = storage.get(candidate_ref.key, version_id=candidate_ref.version_id)
verify_sha256(approved_path, candidate_ref.sha256)
update_path = run_apply_job(approved_path)
storage.put(update_path, immutable=True)
```

This keeps AWS credentials and bucket policy out of the cleanup engine and allows the same engine to run locally, in a container, or behind a different object store later.

## Deployment checks

- Python 3.10 or newer.
- Outbound HTTPS access to Pipefy and Ziflow.
- Only one apply job per board at a time.
- Worker timeout long enough for Pipefy's asynchronous saved-report export.
- Private temporary files removed after successful S3 upload.
- Candidate downloads restricted to authorised operators because report rows contain operational card data.
- Logs retained with the app job, but API tokens and complete API responses redacted.
