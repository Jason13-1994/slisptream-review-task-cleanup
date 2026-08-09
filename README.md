# Ziflow Review Task Cleanup

This tool exports a configured saved Pipefy report and performs two cleanup passes. First it checks each unique Ziflow proof once and captures review tasks whose exact stage or whole proof is completed. It then groups the remaining tasks by proof, batch-checks one parent job card per proof, and captures tasks whose parent job is already terminal. Only the exact cards in the approved CSV can be changed.

The cleanup engine is standalone and can be called by another app as a worker process. For the colleague-app handoff and the recommended S3 report lifecycle, see [`APP_INTEGRATION.md`](APP_INTEGRATION.md). S3 ownership intentionally stays in the host app; this engine accepts and produces ordinary file paths.

Configured boards:

| Board | Pipe ID | Saved report | Report ID |
|---|---|---|---|
| Creative | `305709782` | Active Review Tasks | `301092669` |
| Retail | `305766460` | Active Review Tasks | `301093127` |
| Strategy | `305709783` | Active Review Tasks | `301093128` |
| Media | `305743818` | Active Review Tasks | `301093129` |
| Production | `305787071` | Active Review Tasks | `301093132` |
| Events and Activations | `306828440` | Active Review Tasks | `301093133` |
| PR Management | `306773031` | Active Review Tasks | `301093134` |
| Social Community Management | `305723961` | Active Review Tasks | `301093135` |

Board/report pairs live in `board_reports.json`. The host app can read this file to populate its board selector.

## Credentials

Set both API tokens in the worker environment:

```text
PIPEFY_TOKEN=replace-with-current-token
ZIFLOW_TOKEN=replace-with-current-token
```

The included `.env.example` contains placeholders only. In production, use the host platform's secret manager; do not commit `.env` files or tokens.

## Workflow

1. Select a board with a configured saved review-task report.
2. Run the read-only report command. It exports the saved report and checks each unique Ziflow proof once using four bounded workers; it does not traverse the whole Pipefy board.
3. Remaining proofs are checked through batched Pipefy queries. One representative review task resolves the exact `Review tasks` parent relation; terminal parents add all remaining tasks for that proof as close candidates.
4. Open the candidate CSV and spot-check `Cleanup Action`, the card/proof details, and parent card details.
5. Approve that exact CSV and run the apply command against it. A host app should lock approval to its recorded SHA-256 and S3 object version.
6. Every ready row writes the exact mapped Ziflow member decision. Parent-terminal rows revalidate and write that decision first, then move to `Completed Review Tasks`.
7. Open the update CSV. It contains every attempted card, its action, link, decision before/after, phase/status after, parent context, and any error.

Decision mapping:

| Ziflow member state | Pipefy `ziflow_decision` |
|---|---|
| Approved | Approved |
| Changes Required | Changes required (the exact live Pipefy option) |
| Decision pending | No decision |
| View-only user | No decision |

`Approved with changes`, `Not relevant`, unknown statuses, missing personal review links, and member-link mismatches are kept in the CSV as `Manual review required` and are never used for decision mutations automatically. The independent terminal-parent pass may still close those exact tasks after revalidating the parent.

Parent terminal conditions are `finished_at`, **Completed/Completed Jobs**, **Job Closure**, **Recon and Billing**, **Cancelled/Canceled**, or any phase containing **Finance Recon**. Each configured board also carries its exact live terminal-phase IDs.

## Safety guarantees

- Report generation never writes card data to Pipefy. The only Pipefy mutation is creation of the asynchronous report export.
- Related cards are selected from the exported workbook by proof ID and exact stage ID; the script does not search the board again.
- Parent checks use one representative review card per remaining proof, packed into batches of 25 cards per Pipefy GraphQL request.
- Parent lookup is locked to the configured `Review tasks` relationship. Missing or multiple parents are skipped.
- Pipefy's `finished_at` flag alone does not mean a review task is cleaned up. A review task accidentally moved into Job Closure or Finance Recon remains eligible; only `Completed Review Tasks` is treated as already completed. Retail Finance Recon closures follow the configured Finance Recon → Job Closure → Completed Review Tasks route required by the live phase transitions.
- Reviewer decisions are matched only inside the exact Ziflow stage using the personal review link. It never falls back to another stage or to a display name.
- `--apply` requires `--from-report`; a live rescan is rejected.
- The engine prints the candidate CSV SHA-256. The host app should record it and refuse apply if the approved file changes.
- The approved CSV is the mutation allowlist; apply does not discover extra cards.
- Every unique decision proof and every candidate card are re-read before mutation. Parent-terminal closures revalidate the exact parent relation, parent ID, terminal phase, and destination phase. Reopened work or changed records are skipped and reported.
- Completed proofs/stages whose reviewer cannot be matched safely remain visible in the CSV as `Manual review required`; apply skips them.
- Parent-terminal candidates also require an exact Ziflow stage-member match. Their report rows include a Target Decision, and apply writes it before attempting the move to `Completed Review Tasks`. If the move fails after the write, the update CSV records `ERROR - DECISION UPDATED, CLOSE FAILED` with both the successful decision and the phase error.
- Duplicate or malformed card IDs make the whole apply fail before any mutation.

## CLI usage

Read-only report:

```bash
python3 cleanupapprovals.py \
  --pipe-id 305709782 \
  --pipe-report-id 301092669 \
  --output reports/review_candidates.csv
```

Read an already-downloaded Pipefy XLSX export (useful for a smoke test):

```bash
python3 cleanupapprovals.py \
  --pipe-id 305709782 \
  --source-xlsx active_review_tasks.xlsx \
  --output reports/review_candidates.csv
```

Apply the exact reviewed report (prompts for the row count):

```bash
python3 cleanupapprovals.py \
  --from-report reports/review_candidates.csv \
  --apply \
  --output reports/review_updates.csv
```

Run tests:

```bash
python3 -m unittest -v test_cleanupapprovals.py
```
