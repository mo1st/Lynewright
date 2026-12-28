# Automation rules

An automation rule says: **when** something happens, **and** these checks hold, **start** a production line
(or request an Operator objective). Rules live in the dashboard under **Settings → Internal operator** and can be read
and, with a human approval, written by a connected assistant (`automation.list_rules`, `automation.rule_history`,
`automation.rule_options`, `automation.save_rule`, `automation.delete_rule`).

## 1. When — the trigger

| Trigger | `trigger_config` | Fires |
|---|---|---|
| `schedule` | `{"kind": "daily", "time": "06:00", "timezone": "America/New_York"}` (also `weekly`, `interval`) | at that time |
| `event` | `{"patterns": ["line.run.failed"], "where": [...], "max_chain_depth": 3}` | once per matching event |
| `condition` | `{"all": [...], "any": [...]}` | once each time the conditions become true |

Every production line run publishes `line.run.started`, `line.run.waiting`, `line.run.done`,
`line.run.done_with_errors`, `line.run.failed`, `line.run.rejected` and `line.run.cancelled`. The event payload
carries `line_id`, `line_name`, `run_id`, `project_id`, `status`, `previous_status`, `stage_id`, `error`,
`chain_depth`.

`where` is a list of filters that must all match: `{"path": "payload.line_id", "op": "eq", "value": "my-line"}`.
Paths: `type`, `project_id`, `payload.<field>`. Operators: `eq neq gt gte lt lte in`.

`max_chain_depth` (1–10, default 3) is the loop protection: a run started by an automation can start the next
one only up to that many links; a longer chain is recorded as `suppressed_chain_depth` and nothing starts.

## 2. Only if — the guard (optional, any trigger type)

```json
"guard": {
  "conditions": {
    "all": [{"metric": "line.last_run_status", "metric_args": {"line_id": "source"}, "op": "eq", "value": "done"}],
    "any": [{"metric": "clock.weekday", "metric_args": {"timezone": "America/New_York"}, "op": "lte", "value": 5}]
  },
  "decide": {"line_id": "my-decider", "payload": {"run": "{{event.payload.run_id}}"},
             "path": "stages.check.output.go", "op": "eq", "value": true, "timeout_seconds": 900}
}
```

**`conditions`** are read at the moment the trigger arrives. Every `all` clause and at least one `any` clause
must hold; a metric without a value never passes. Otherwise the firing is recorded as `skipped_guard` with the
clause that stopped it, and a schedule simply moves on to its next time.

| Metric | Arguments | Meaning |
|---|---|---|
| `line.last_run_status` | `line_id` | status of the line's latest run, or `never_run` |
| `line.consecutive_failures` | `line_id` | how many of its latest finished runs failed in a row |
| `line.seconds_since_last_success` | `line_id` | seconds since it last finished successfully |
| `line.seconds_since_last_run` | `line_id` | seconds since its latest run started |
| `line.runs_count` | `line_id`, `status`, `window_seconds` | runs started in the window (default 24 h) |
| `runs.active_count` | – | line runs queued or working now |
| `reviews.pending_count` | – | line runs waiting for a person |
| `clock.hour`, `clock.weekday` | `timezone` | local hour 0–23; weekday 1 = Monday … 7 = Sunday |
| `jobs.failed_count`, `jobs.pending_count`, `events.count` | `window_seconds`, `event_type` | platform counters |

`GET /api/operator/automations/metrics` returns this list for the running version.

**`decide`** is the custom-logic option. The decider is an ordinary production line: it can call any installed
operation, branch, or wait for a human review. It is started first; the firing shows `deciding`. When it
finishes, the value at `path` (`status`, `vars.<name>`, or `stages.<stage id>.status|output.<field>`) is compared
with `op`/`value` (default: exactly `true`):

* yes → the action starts; its payload may use `{{decision.value}}`, `{{decision.run_id}}`,
  `{{decision.vars.<name>}}`, `{{decision.stages.<stage id>.output.<field>}}`;
* no, or a reviewer rejected the decider run → `declined_by_decider`, nothing starts;
* the decider failed or did not finish within `timeout_seconds` (30 s – 24 h) → `failed`, with a notification.

The platform runs no user-written code itself; all logic runs inside the decider line's sandboxed operations.

## 3. Start — the action

`{"line_id": "<line>", "payload": {...}}`. Payload strings may use `{{due_date}}`, `{{due_at}}`,
`{{triggered_at}}`, `{{event.<path>}}` (event triggers), `{{automation.id|name|project_id}}` and
`{{decision.<path>}}` (with a decider). A string that is exactly one reference keeps the value's type. End a
reference with `?` to accept a missing value; without it a missing value fails the firing.

One line run works at a time: a firing that would start a line while another run is working waits
(`waiting_busy`, or `deciding` after a yes) and is skipped after 4 hours.

## Changing one setting

Over MCP, `automation.save_rule` accepts only the change. Read the rule with `automation.list_rules` and pass its `rule_hash`:

```json
{"automation_id": "oam_…", "expected_hash": "<rule_hash>",
 "edits": [{"path": "/action/payload/mood", "value": "calm"},
           {"path": "/action/payload/notes", "old_text": "Write fast", "new_text": "Write slowly"}]}
```

A rule that changed since it was read is refused, not overwritten. The forms of an edit are in `docs/assistants.md`.

## 4. Why did it (not) run — firing history

`GET /api/operator/automations/{id}/firings` and `automation.rule_history` return each firing with a `summary`
sentence and a `detail` object (guard readings, decider run id and answer).

| Status | Meaning |
|---|---|
| `dispatched` | started (the `request_id` is the line run) |
| `skipped_guard` | a guard condition did not hold |
| `deciding` / `declined_by_decider` | decider line running / said no |
| `waiting_busy` / `skipped_busy` | waiting for the VPS / gave up after 4 h |
| `suppressed_chain_depth` | loop protection |
| `suppressed_cooldown` | cooldown still active |
| `skipped_missed` | scheduled time passed while the scheduler was down |
| `failed` | see the reason |

`failed`, `skipped_busy`, `skipped_missed` and `suppressed_chain_depth` send the owner one message in the linked
chat, with what happened and what to do; `told_owner` is `waiting`, `yes` or `no`. A message that did not arrive is
sent again until it is `LYNEWRIGHT_FAILURE_MESSAGE_MAX_AGE_SECONDS` old (default 24 hours). Switch it off with the
notification class `rule_failed`.
