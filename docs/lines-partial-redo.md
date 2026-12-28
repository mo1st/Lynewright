# Redo only the affected part of a line run

These fields let a production line fix one part of a run without starting the whole run again.

## Review gate: redo on refusal

| `gate:review` field | Default | Meaning |
| --- | --- | --- |
| `on_reject` | `end` | `end`: refusing ends the run as `rejected` (unchanged behaviour). `redo`: a refusal **with a reason** re-runs the stage that made the item, then the stages that read it, then sends the review again. |
| `max_redo_rounds` | `3` | 1–5. When the rounds are used up, the next refusal ends the run. |
| `redo_stage` | — | Stage that redoes refused items. Without it: the item's own `redo_stage`, else its `source_stage`, else the stage its template reads. |

- A refusal without a reason always ends the run.
- Items refused for different producers re-run each producer once, then the stages that depend on any of them.
- The reason reaches the producer like an Edit / change request: `run.vars.review_feedback`, appended to the operation's instructions, and the new template `{{review.feedback}}`.
- The repeated review says "Round N of M".

## Stages: reuse and automatic retry

| Operation stage field | Default | Meaning |
| --- | --- | --- |
| `reuse_unchanged` | `true` | When a redo or change request re-runs this stage and its operation, resolved arguments and reviewer notes are identical to the last successful run, the previous output is kept (event `stage.reused`) and nothing is executed. Set `false` for stages that must always run. |
| `auto_retry` | `1` | 0–6. How often a step starts again by itself after a technical failure: time limit, a call that ran over its time budget, out of memory, a killed job, HTTP 429 or 5xx, `sandbox_creation_failed`, export rejected, full storage, lost runner contact, a step that stood still. No failure message is sent while tries are left. Format, credential, validation and line errors are never retried automatically. |

How an automatic try works:

- It waits first: 1, 10, 30 and 60 minutes before the first, second, third and every later try. The setting `LYNEWRIGHT_LINE_AUTO_RETRY_DELAYS_SECONDS` changes the pauses (a comma-separated list of seconds). A step that publishes waits at least 5½ minutes: a platform does not list a fresh post at once. `runs.diagnose` says when the next try starts.
- After the first one, no try starts later than three hours after the step began (`LYNEWRIGHT_LINE_AUTO_RETRY_MAX_SECONDS`, 0 = no limit). A step that runs into a long time limit again and again so stops before it keeps the next lines waiting for too long. Time on hold does not count, and asking a job that still works has no such limit. A person's Retry, and a review that repeats the step, bring new tries and new time.
- A job that is over is started again as a new attempt with a fresh idempotency key. A job that may still be working is only asked again, and an attempt whose outcome never arrived is repeated under its own key. The Retry button and `runs.retry_stage` follow the same rules.
- An `async_operation` that publishes (`publish…`) is started again under its own key only. It first looks which platforms already have the post and posts only where it is missing.
- An `operation` that publishes in one call is started again by itself only when the request never arrived. Otherwise the post may already be online, so a person decides.
- A planned try is dropped when the run ended or went on without the step in the meantime.
- When all tries are used, the run stops and the message says how often it was tried.
- A step that is refused only because the other side is full (HTTP 429) uses up no try. It waits in line and asks again every 20 seconds for up to two hours (`LYNEWRIGHT_LINE_BUSY_RECHECK_SECONDS`, `LYNEWRIGHT_LINE_BUSY_MAX_WAIT_SECONDS`).
- The watchdog finishes what a restart of the server interrupted: a stored result that never reached its step, a failed step whose next try was never planned, and a run that stands between two steps or never began. It leaves a run alone that stood still for more than a day: what it would publish is out of date.
- A question that cannot be sent to the reviewer is sent again for about two hours (`LYNEWRIGHT_LINE_GATE_DELIVERY_RETRY_LIMIT`, 12 tries). A failure message that cannot be sent is tried again every 15 minutes for a day, as long as the run still stands failed.

## Scheduled line actions: date placeholders

An operator automation whose `action` starts a line (`{"line_id": ..., "payload": {...}}`) may use these placeholders in any string of `payload`:

| Placeholder | Value |
| --- | --- |
| `{{due_date}}` | The firing's due date, `YYYY-MM-DD`, in the schedule's `timezone`. |
| `{{due_at}}` | The firing's due time, ISO 8601 UTC. For event triggers this equals `triggered_at`. |
| `{{triggered_at}}` | When the automation actually fired, ISO 8601 UTC. |

Any other `{{...}}` in the payload is refused when the automation is saved.

Example: daily at 06:00 Paris time.

```json
{"name": "Daily line", "trigger_type": "schedule",
 "trigger_config": {"kind": "daily", "time": "06:00", "timezone": "America/New_York"},
 "action": {"line_id": "<line id>", "payload": {"topic_key": "daily-{{due_date}}"}}}
```
