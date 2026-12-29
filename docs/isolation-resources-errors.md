# Isolation, resources and errors

When you join several projects from different people, three questions matter:

1. Can one project harm another, or read what it should not? → [Isolation](#isolation)
2. Can one heavy project take the whole server? → [Resources](#resources)
3. What happens when one of them fails in the middle of the night? → [Errors](#errors)

This page says what Lynewright does, what you can set, and [what it does not do yet](#what-is-missing).

![Lynewright in the middle, with the lines, the results and the encrypted keys. Around it, each tool in its own container with its own memory, processor and network limits. One tool has failed: its step waits and tries again, and the other tools go on.](assets/isolation.svg)

## Isolation

The rule is: a tool gets its input and gives back a result. It does not get the database, the other tools or the keys of others.

### How each kind of tool is kept apart

| Kind of tool | Where it runs | What it can reach |
|---|---|---|
| **Python package** | In its own container, one for each integration. Not as administrator, and its files are read-only | Only Lynewright itself, unless its signed catalogue entry allows the internet. No database, no Lynewright files, no open port |
| **Program built from its source** | Built without network and with install scripts switched off. Then it runs in its own container without a direct network | Only the web hosts you approved, through a controlled connection |
| **Command-line program** | In a small wrapper that you start as its own container. The [template](integrations/cli-wrapper.md) is already locked down | An internal network that has no way out. The command is a fixed list of words, never a shell |
| **Web API or MCP server** | Somewhere else. Lynewright only calls it | What you send to it. Addresses inside your private network are blocked, unless the server owner named one |

A runner even refuses to start when it can see Lynewright's data.

### Keys and passwords

They are stored encrypted. A line contains only the name of a key, never its value. When a package runs, it receives only the keys that it declared **and** that you connected to it in this project.

### Projects

Lines, runs, reviews, files and connections belong to a project. You can give an assistant access to one project only. Use separate projects for separate customers, or for tests and real work.

### What a new tool must pass

- An installation from outside the signed catalogue shows a summary first, and an administrator confirms it. With `LYNEWRIGHT_INSTALL_POLICY=catalogue-only` nothing else can be installed.
- You approve what a tool may do before a line can use it.
- If the file is not the same any more as in the summary, it is not installed, and you look at it again.

[Integration security](integrations/security.md) and [Runners](integrations/runners.md) have the details.

## Resources

### Each tool has a fixed size

A container cannot take more than its limit. If a tool needs too much memory, only that tool is stopped.

| Limit | At the start | Where to change it |
|---|---|---|
| Python package | 1 processor core, 512 MB memory, 128 processes, 64 MB + 256 MB for temporary files | Its catalogue entry, or the generated container file |
| Command-line template | The same | `docker-compose.yml`, and `limits` in the command file: time, output size, jobs at the same time |
| Program built from source | Set by whoever installs the worker, below what the server really has | **Settings → Resource limits**: memory and processor for each, memory for all together, how many at once, build time |

### Limits for the work itself

| What | At the start | You can set |
|---|---|---|
| Items of a list at the same time (`concurrency`) | 1 | up to 10, for each step |
| Items in one list (`max_items`) | 100 | up to 500, for each step |
| Longest wait for one call (`timeout_seconds`) | 30 seconds | up to 300, for each step |
| Longest AI writer step | 5 minutes | up to 20 minutes |
| Codex calls in a day | 400 | 0 to 10,000. When they are used up, the next AI provider is tried |

The last two are in **Settings → Limits**. An AI assistant cannot change its own limits there, or the ones under **Resource limits**. Only an administrator can.

### When there is more work than room

- Work waits in a queue that is stored in the database, so a restart does not lose it.
- **One worker does one step at a time.** Steps go in the order in which they became ready, and this is also true for the items of a list. For long work, use a step of the kind `async_operation`: it starts the job, frees the worker, and asks later whether the job is finished. So several long jobs, or several items, can really run at the same time.
- A tool that says "I am full" (HTTP 429) is not a failure. The step asks again every 20 seconds, for up to two hours, and uses up no try.
- A rule that would start a line while another run is working waits for up to 4 hours. If it gives up, you get a message.

## Errors

### What happens when something goes wrong

| What goes wrong | What Lynewright does | What you do |
|---|---|---|
| A service is away for a few seconds | Tries again up to 3 times, after 5, 10 and 20 seconds. This works for every step, also for one item of a list | Nothing |
| It lasts longer, a job takes too long, or it runs out of memory | A single step waits 1 minute and starts again by itself, once. You can allow up to 6 such tries (`auto_retry`). The pauses grow from 1 minute to 1 hour, and no try starts later than 3 hours after the step began | Nothing. You get a message only when no try is left |
| A tool is full | The step waits in line | Nothing |
| A wrong password, a wrong format, a mistake in the line | Stops at once, because trying again would not help | Repair the cause, then retry this step |
| One item of a list fails | The other items go on (`on_item_error` can also stop the list) | Retry only the failed items |
| The AI gives an unusable answer | If the line says so, goes back and asks again, with the reason (`on_content_failure`, at most twice) | Nothing, or change the instructions |
| You do not like a result | With `on_reject: redo`, makes it again with your reason, up to the number of rounds you set | Write what should be different |
| The server restarts | The queue is kept. A check afterwards finishes what was interrupted | Nothing. A run that stood still for more than a day waits for you |
| A step stands still | After 15 minutes without a sign of life it counts as a passing fault: a new try, and then a message. It cannot hang in silence | Press **Retry** if the message comes |
| A post may already be online, but the answer never came | Does not post blindly a second time. It looks first, or asks you | Look at the account, then decide |

### Repair without starting again

Finished steps are kept, so you do not pay twice for the same work.

- **Retry one step.** In the dashboard, in Telegram, or by asking your assistant.
- **Change the line and go on.** A new run can continue from the failed one, as long as the earlier steps are the same.
- **Hold.** Stop one run, or a whole line, while you repair something. The step that is working finishes. **Release** goes on from the same place.
- **Stop a series of failures.** **Settings → Limits → Hold a line after failed runs** holds a line by itself after the number you choose. It is off at the start.
- **Go back.** An earlier version of a changed line can be restored.

Why did it fail? The run page shows the step, the reason and what to do. An assistant can read the same with `runs.diagnose`.

### You hear about it

- **A failed run** sends one message with the reason, a suggestion and three buttons: retry this step, restart the run, cancel. This needs [Telegram](telegram.md).
- **The health watch** looks every minute: tools that lost contact, late rules, AI limits, disk space, database size, sign-ins that end soon, messages that did not arrive, old backups. It tells you once when something breaks and once when it works again. Ask your assistant "Is everything OK?" to see it at any time.

It only looks and tells. It does not repair anything by itself.

## Settings to copy

Two careful steps, for work that costs money or time. The first one checks a list, the second one makes one long report:

```json
{
  "stages": [
    {
      "id": "check",
      "kind": "for_each",
      "items": "{{run.vars.pages}}",
      "contract": "example.checker",
      "operation": "check_page",
      "input": { "url": "{{item.url}}" },
      "concurrency": 2,
      "max_items": 50,
      "on_item_error": "continue",
      "timeout_seconds": 60
    },
    {
      "id": "report",
      "kind": "operation",
      "contract": "example.reporter",
      "operation": "make_report",
      "args_template": { "pages": "{{stages.check.items}}" },
      "auto_retry": 3,
      "timeout_seconds": 300
    }
  ]
}
```

- **check:** at most two pages at a time, never more than 50, and one bad page does not stop the others.
- **report:** up to five minutes, and three more tries after a longer fault. `auto_retry` is for single steps; a list has the retry for each item instead.

[Production lines](lines.md) explains every field, and [Redo only a part](lines-partial-redo.md) every repair.

## What is missing

Better to know it before you start:

- **No fair shares between lines yet.** You cannot say "this line goes first" or "this project may use only a third". Work is done in the order in which it became ready.
- **One step at a time for each worker.** See [above](#when-there-is-more-work-than-room).
- **The network of a package is all or nothing.** Its container has no internet, or all of it. A list of allowed hosts exists only for programs built from source.
- **Services that you run yourself are as safe as you make them.** Lynewright does not put a lock around a container that you started on your own.
- **A container is not a perfect wall.** Do not run software that you do not trust at all on a server with important data.
- **`LYNEWRIGHT_ALLOW_INPROCESS_PACKAGES=1` switches the containers for packages off.** It is for development. The dashboard shows a red warning.
- **Backups do not start by themselves.** `POST /api/settings/backups/run` makes one. Start it from your own schedule.

[Known limits](integrations/known-limits.md) has the technical list.
