# Production lines

Production lines pass JSON data from one declared integration operation to the next. Stages run in order, and a stage can read `run.vars` or the output of an earlier stage with a template such as `{{stages.list.output.items}}`.

Manual `gate:review` stages can use the line's `review_by` policy. Set `review_by` to `telegram` to send a Telegram message with **Approve** and **Reject** buttons and require a linked reviewer for the same project before a run starts. These gate decisions cannot be submitted through the dashboard or an assistant. Connect the bot and link the reviewer under **Settings → Telegram** first. The Telegram-only policy covers generic `gate:review` stages; integration-specific operation reviews keep their declared review flow.

When a Telegram review is followed by stages that publish to two or more platforms, **Approve** does not publish yet. A second message lists the platforms from those stages, each with a tick, and nothing goes out until the reviewer taps **Publish**. Only the ticked platforms are published; a stage with none of them left is skipped and the run still ends `done`. **Publish nothing, I'll do it myself** approves the result and skips all of them. The review stays open until the question is answered, so its reminder, expiry and change buttons apply to it too. A publishing stage is an operation named `publish…` with a fixed `services` list in its arguments. Set `"ask_platforms": false` on the review stage to publish everywhere without the question, or `LYNEWRIGHT_LINE_ASK_PUBLISH_PLATFORMS=false` to switch it off for the whole server.

## Passing data between integrations

Use a map stage to pick fields, supply constants, filter, sort, or limit a list. Use a `for_each` stage when an integration operation must run once for every item. Each item keeps its own input, output, status, error, attempt count, and media references. The line runner dispatches those calls through the same operation catalogue and async path used by regular stages. A following review gate can present the per-item outputs and media links before a later stage continues. Choice gates use `options_template` and `options_limit` to present a run-level selection from line context. A choice can also offer two extra buttons. `drop: true` (or `{"keep_fields": [...], "label": "..."}`) adds a Drop button per option: the option leaves the choice at once, the rest are sent again, and its `keep_fields` are recorded in `run.vars.choice_dropped.<gate id>`, where a rule's `{{history_all.vars.choice_dropped.<gate id>}}` finds it in later runs whatever they ended as. `regenerate: {"rerun_from": "<earlier operation stage>", "max": 1-5}` adds a New options button: that stage and the stages reading it run again with the options shown so far as reviewer notes, so it cannot offer them again. Dropping the last option asks for new ones when `regenerate` allows it.

The example follows a generic list → map → for each → review → notify sequence. It contains only data mappings and declared operation references; there are no expressions or scripts.

```json
{
  "stages": [
    {
      "id": "list",
      "kind": "operation",
      "contract": "example.generic",
      "operation": "list",
      "args_template": {}
    },
    {
      "id": "pick",
      "kind": "map",
      "items": "{{stages.list.output.items}}",
      "fields": {
        "value": "{{item.value}}",
        "position": "{{item_index}}",
        "source": "declared-list"
      },
      "where": { "path": "value", "op": "exists" },
      "limit": 100
    },
    {
      "id": "each",
      "kind": "for_each",
      "items": "{{stages.pick.output.items}}",
      "contract": "example.generic",
      "operation": "process",
      "input": { "value": "{{item.value}}" },
      "concurrency": 2,
      "max_items": 100,
      "on_item_error": "continue"
    },
    {
      "id": "review",
      "kind": "gate:review",
      "items_template": "{{stages.each.items}}"
    },
    {
      "id": "notify",
      "kind": "notify",
      "message_template": "Completed {{stages.each.output.succeeded}} items."
    }
  ]
}
```

The `for_each` stage defaults to one concurrent call and a 100-item limit. Its concurrency can be raised to 10; `max_items` can be raised to 500. `on_item_error` accepts `continue`, `stop` or `ignore`. With `continue`, the line records `done_with_errors` when some items fail and waits for the retry decision; failed items can be retried without rerunning successful items. Items with the same input are spare tries of one request (unless the arguments use `item_index`): when one of them succeeds, the failed ones send no alert and the run itself still ends as `done`; when all of them fail, one alert is sent. With `stop`, remaining queued items are skipped after a failure. If every item fails, the stage and the run fail; `ignore` works like `continue` but makes the stage optional: it ends as `done_with_errors`, `{{stages.<id>.items}}` is an empty list, and the run goes on.

Map `fields` accept direct `item` or `item_index` references and JSON constants. Its optional `where` clause supports `=`, `!=`, `>`, `>=`, `<`, `<=`, and `exists`; `sort` uses a relative field path and `asc` or `desc`; `limit` is bounded to 500. Templates are references only. The definition validator rejects unknown stage fields and item references outside their owning map or `for_each` stage.

At run time, the Items tab shows each input and output, status, error, media links, attempts, and progress. The existing review gate can approve or refuse each item. The integration operation's declared output schema can be compared with `item` references while editing; the builder warns when a referenced item field is absent from that schema.

## Correcting a failed stage

`on_content_failure: {"rerun_from": "<stage id>", "max": 1 or 2, "note": "<text>"}` lets a line correct a wrong result by itself. When the stage fails for a reason that is not technical, every stage from `rerun_from` to the end runs again with fresh idempotency keys, at most `max` times. `rerun_from` names an earlier stage or the stage itself. Name the stage itself when only its own answer was wrong, so that the good stage before it is kept. It must be an `operation`, `stepped_operation` or `async_operation` stage, and no gate may lie between it and the failed stage.

The stages that run again can read `{{run.vars.recovery.<failed stage id>}}` (empty before the first failure). It holds the note and then the failure, at most 2,000 characters. When the failed stage was a container job, the failure starts with what the job printed: the problems from its JSON report, or its output lines, with secrets removed. The execution error follows if there is room. Only the end of each output stream is stored (3,000 bytes), so a check should print its findings last, on short lines. A `for_each` stage passes on its item errors only.

## When an approval is asked again

An approval covers what the person saw and what the line was going to do with it. Continuing a failed run, or retrying a stage, keeps the approval when both are the same. It is asked again, with a short note about the reason, when:

- a value the review showed, or a later stage uses, was changed in `runs.start` with `continue_from_run_id`;
- the line was changed after the approval, in the stages that the approval releases or in who may review;
- the results of an earlier stage are made again.

Finished work before the decision is reused, and a result that is already published is not published twice. `runs.start` returns `approval_note` when it will ask again. A retry inside the old run cannot ask by itself, so it is refused with the reason: continue it as a new run. Nothing is asked when another review still comes before anything leaves Lynewright.

The same holds for `gate:choice` and for a step that waited for a person to choose pictures.

## Correcting a finished result

A line can let an assistant correct what it made: change the file the result was made from, look at new pictures of it, and make the result again. The result is not published by this. The corrected version asks for approval like every run, and the question about the version before it is closed with "Replaced by a corrected version."

A line allows it with an optional `corrections` block beside `stages`:

```json
"corrections": {
  "file": {"stage": "plan", "path": "out/report.json"},
  "rerun_from": "plan",
  "preview_until": "preview_stop",
  "keep": {"charts": {"stage": "charts", "path": "out/charts.zip"}},
  "pictures": [{"stage": "render", "path": "out/sheet-1.jpg"}, {"stage": "plan", "path": "out/sheet-1.jpg"}],
  "times": [{"stage": "render", "path": "out/times.json"}],
  "guide": {"media_id": "med_...", "sha256": "...", "bytes": 3100},
  "words": {"media_id": "med_...", "sha256": "...", "bytes": 41000},
  "minutes": 25
}
```

| Field | Meaning |
| --- | --- |
| `file` | The JSON file that may be changed, as an output of a stage. |
| `rerun_from` | The first stage that runs again. It gets the changed file and checks it. When it fails, the change counts as refused, and the assistant shows the reasons it printed. |
| `preview_until` | Optional. A condition stage after it that ends a preview. |
| `keep` | Optional. Files of the version before, given to the new run so that unchanged work is not done again. |
| `pictures`, `times` | Optional. Overview pictures, and a JSON file `{"sections.0": [0.0, 2.4]}` that says when an element appears, in seconds, for sound or video. The first stage in the list that has such files is used. |
| `guide`, `words` | Optional. Uploaded text files: what may be changed, and the names that are allowed, one per line as `kind | name | meaning`. |
| `minutes` | Optional. About how long a corrected version takes. |

A corrected run continues from the earlier one, whatever its state is, as long as it is not still working. It keeps the variables of that run. Only those that make the idempotency keys of the repeated stages unique get a new value. It has one more variable, `correction`: `of_run`, `number`, `preview`, `summary`, `file` and `kept.<name>`. A normal run does not have it, so write references to it with `?`.

An entry of a list in `args_template` may carry `"$when"` with one reference. The entry is used, without `$when`, only when that value is there:

```json
{"$when": "{{run.vars.correction.file?}}", "path": "changed.json",
 "artifact_id": "{{run.vars.correction.file.media_id?}}",
 "bytes": "{{run.vars.correction.file.bytes?}}", "sha256": "{{run.vars.correction.file.sha256?}}"}
```

The condition stage of a preview is `{"id": "preview_stop", "kind": "condition", "when": {"action": "stop", "path": "run.vars.correction.preview?", "truthy": false}}`. A normal run and a full correction go on there; a preview ends as `done`.

Corrections do not count for a line's automatic hold, its metrics or the busy check of schedules. A preview and a refused change send no message and start no rule. If a correction fails later, that is reported as usual, and the version before it can still be approved. A version that was already published stays online; approving its correction publishes a new post.

The tools for assistants are described in [Connect an assistant](assistants.md#correcting-a-finished-result).

## Making a new result on request

A rule starts results by itself. A person can ask an assistant for one more, of any kind the project has. The kinds are described in one setting, `platform.creations`:

```json
{"kinds": [{
  "id": "report", "name": "Weekly report", "about": "A short report on one topic", "project_id": "docs",
  "rule": "oam_...", "without": ["start_day"],
  "vars": {"topic": "{{number}}", "invocation_key": "report-{{number}}-{{key}}"},
  "file": {
    "store": "store", "entry": "reports/{{number}}.json", "numbers": [901, 999], "set": {"id": "report-{{number}}"},
    "title": "title", "texts": {"summary": "about.summary", "labels": "about.labels"}, "examples": ["007"],
    "index": {"path": "index.json", "append": {"order": "{{n}}"},
              "set": {"entries.{{number}}": {"title": "{{title}}", "summary": "{{summary}}", "labels": "{{labels}}"}}}},
  "topics": {"done_var": "already_made", "mark": {"stage": "shown", "items": "items", "field": "t"}},
  "fields": {"level": {"var": "look.level", "about": "How hard", "one_of": ["easy", "hard"], "default": "easy"}},
  "guide": "How to write one ..."
}]}
```

| Field | Meaning |
| --- | --- |
| `rule` or `line` | What makes it. With `rule`, the line version and the variables of that rule are used, also while the rule is switched off, so a kind always follows the version that is live. Values only the rule can fill in, such as its history, are left out. |
| `without`, `vars` | Variables that are removed, and set. `{{number}}` is the number of the entry, `{{n}}` the same as a number, `{{key}}` eight new characters, `{{today}}` the date in UTC, `{{title}}` the title of the file. |
| `file` | The kind is made from one JSON file of a ZIP file, the variable `store`. A new file gets the next number of `numbers`, and `set` writes it into the file. `title` says where its title is. `index` adds it to a list inside the store; `texts` gives other places of the file a name, so that `index` can use them as they are. `examples` are shown to the assistant; `sample`, a complete file written in the setting itself, is shown before them. |
| `topics` | Prepared entries: the files that are already in the store can be made as well. `done_var` names a variable with the entries made before; `mark` finds a stage output that holds the SHA-256 of every entry shown to a person. |
| `fields` | Values a person may choose. `one_of`, `count` (for a list, joined with `join`), `max`, `required` and `default` are checked; `count_var` gets the length of the list. |
| `guide`, `note` | Text for the assistant. |
| `off` | `true` hides the kind. |

A written file needs a line with a `corrections` block. Its place in the store is filled with an example, and the file itself is given as the changed file of a correction, so the first content stage checks it strictly and a preview shows pictures. The run has `correction.created`, an empty `of_run`, and starts at the first stage. Every later change is an ordinary correction. A finished result asks for approval if the line does; a kind whose line publishes without asking is only started with a clear yes. The texts of `index` are taken from the file as it was first sent.

Check and store the setting on the server with `python -m app.services.line_creations kinds.json`; `show` prints it. The tools for assistants are described in [Connect an assistant](assistants.md#making-a-new-result).

## Holding runs and lines

A hold pauses work while something is fixed, and a release lets it go on from exactly where it stopped. You can hold and release from the run page and the line page, or from an MCP client. Anyone who may retry a run may hold and release it.

| MCP tool | What it does |
| --- | --- |
| `runs.hold` (`run_id`, `reason`) | The stage that is working finishes and its result is stored. No further stage starts. |
| `runs.release` (`run_id`) | The run goes on with its next stage. |
| `lines.hold` (`line_id`, `reason`, `include_active`) | New runs are still created, whoever or whatever starts them, but each one waits at its first stage. With `include_active: true`, runs that are active now are held too. |
| `lines.release` (`line_id`, `release_runs`) | The line works normally again and the runs it held go on. With `release_runs: false` those runs stay held until each is released. |

A hold is not a status. A held run keeps its status and also shows **Held**, with the reason, who held it and since when. `runs.diagnose` says what the run is waiting for and how to release it. Every hold and release is recorded with its actor and reason. Repeating a hold or a release changes nothing.

While a run is held:

- A job that was already submitted is still checked, and its own time limit still applies. A `for_each` stage finishes the items that are working and starts no new ones.
- Review and choice decisions are recorded, and the next stage waits. Reminders and time-outs of a waiting decision stand still.
- An automatic retry waits for the release. Retrying a stage or its failed items by hand is refused; release the run first.
- A run that fails keeps its hold. Releasing it does not retry it.
- Cancelling works and ends the hold.

A run you held yourself stays held when its line is released. To try a fix on one run first, release only that run while its line stays held. Releasing a line lets all its waiting runs go on at once; if your server handles one heavy job at a time, use `release_runs: false` and release them one after another.

Do not edit the line while its runs are held if you want them to go on: a run belongs to the version of the line it started with, and it ends as failed when it is released on a changed line. Its finished stages are kept, so you can start a new run that continues from it.

To hold a line automatically, set **Settings → Limits → Hold a line after failed runs** to the number of failed runs in a row. It is off (0) by default. The line then shows which run failed last and why. Failures from before the last release are not counted again.
