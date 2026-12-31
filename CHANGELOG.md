# Changelog

Changes that users or contributors will notice.

## Unreleased

## 0.2.1 - 2026-12-31

The [third release](https://github.com/mo1st/Lynewright/releases/tag/v0.2.1). Only a repair, nothing new to learn.

### Fixed

- Lynewright used more and more of the processor while nothing happened, because its background checks read every finished run and step again and again. On a server with a few hundred runs the idle load fell from about a third of one processor core to about 6 %.
- A waiting tool container gets new work at once instead of asking four times a second.

## 0.2.0 - 2026-12-31

The [second release](https://github.com/mo1st/Lynewright/releases/tag/v0.2.0).

### Added

- **Apps.** Lynewright builds and runs whole programs from a GitHub project or from files: Python, JavaScript and TypeScript, Go, Rust, Java and Kotlin, PHP, Ruby, .NET and plain web pages. You see the plan first and say yes. Each app runs closed off, starts again after a crash, and keeps its old version when a new one fails. A language is one settings file. See `docs/apps.md`.
- **Start from an idea.** One sentence becomes a working app or line, with ready-made apps for common wishes and an AI for the rest, if you connected one.
- The **app helper**, a small program for the computer that runs apps (Linux, or Windows with WSL). See `apphelper/README.md`.
- Tools made by themselves: from the help text of a command-line program, the functions of a Python library, and the routes of a web program. Every option is a normal form field.
- Forms for every kind of step in the line editor, and a file box to choose or upload a file in a step and in **Start run**. A new **Ask a person** step shows the result of the step before it. JSON is still there under **For experts: the line as JSON**.
- Easier installers (`installers/`): a double-click on Windows, one short line in Terminal on the Mac. They are new and have not run on many computers yet.
- 21 tools for assistants: `apps.*` and `ideas.*`.
- A guide to finding projects on GitHub and joining several of them in one line ([Combine projects](docs/combine-projects.md)), with six goals and real projects. The front page starts with it.
- A guide to [isolation, resources and errors](docs/isolation-resources-errors.md): how projects are kept apart, which limits you can set, what happens when something fails, and what is missing.
- Two more example lines: launch a product with several projects, and watch the ads.
- A short film on the front page that shows the idea.

### Changed

- `install.sh` uses Podman when Docker is installed but not started. The services start again after a restart of the computer.
- Only an administrator of the server creates workspaces and decides which workspaces may use a stored credential. Existing connections keep working. See [Credentials and workspaces](docs/users-and-sign-in.md#credentials-and-workspaces).

### Fixed

- Removing an integration could delete stored credentials that it only mentioned, also for people who are not administrators of the server. Now only an administrator can delete credentials there, and only those that the integration really used alone.
- A hostile API description or integration file can no longer stop the server.
- The container files name their images in full, so an install with Podman on Ubuntu works.
- Pictures from an AI provider work for every provider that can make them.
- A file that is stored already can be given to a tool by its id. Before, the form offered it and the server refused it.
- Later steps can choose the fields that a web API answers. Before, the form did not know them.
- A failed job of a command-line program shows what the program wrote.

## 0.1.0 - 2026-12-29

The [first release](https://github.com/mo1st/Lynewright/releases/tag/v0.1.0).

### Added

- The front page and the assistant guide say how to control Lynewright from the Gemini or ChatGPT app without a command line, with the current rules of each app.
- A new front page, a step-by-step [start guide](docs/getting-started.md), a page about the [demos](docs/demos.md) with pictures, [questions and problems](docs/faq.md), a [list of all guides](docs/README.md) and [support](SUPPORT.md).
- A fourth demo line: check pages, keep the slow ones, ask a person. It shows how `map` filters and sorts.
- **Start run** in the dashboard shows the values that a line needs, or says that it needs none. `GET /api/production-lines/{line_id}` has them as `inputs`.
- A step that meets a passing fault starts again by itself up to six times (`auto_retry`), after growing pauses, and nothing is published twice. The failure message comes only when all tries are used. See `docs/lines-partial-redo.md`.
- A step that is called again (refused because the other side was full, or not finished yet) really asks again. Before, it only got the stored first answer: a full executor failed the step after 20 seconds, and a post that a platform needed long for was never finished.
- An assistant can correct a finished result: `corrections.open`, `corrections.words`, `corrections.change` and `corrections.look` show the file it was made from, change it, show a preview and make a corrected version that asks for approval and replaces the old question. A line allows it with a `corrections` block. See `docs/lines.md` and `docs/assistants.md`.
- A list entry in `args_template` may carry `"$when"`: it is used only when the value it names is there.
- After **Approve** in Telegram, a line that publishes to several platforms asks which ones it should publish on. The others are left for you. See `docs/lines.md`.
- Uploads take any file. PDF, Word, Excel, PowerPoint, OpenDocument, EPUB, CSV, Markdown and ZIP keep their type; everything else is stored as a plain download.
- Complete example lines (`docs/examples.md`) and a guide to everything that can be changed (`docs/make-it-yours.md`).
- The kinds of result in `platform.creations` can name any text of a file (`texts`), and picture search takes its sources and their order from `LYNEWRIGHT_ASSET_SEARCH_PROVIDERS`.
- Hold and release for runs and lines, from the dashboard, REST and MCP (`runs.hold`, `runs.release`, `lines.hold`, `lines.release`). The stage in flight finishes; the next one waits. A new limit can hold a line automatically after repeated failures (off by default).
- Managed mode for the server tools (off by default): an assistant can prepare and test a file change, and write it, undo it or restart a listed service after a person approves. See `docs/vps-control.md`.
- Issue and pull request templates, and this changelog.
- `on_content_failure` may name the stage itself in `rerun_from`: only that stage and the ones after it run again, not the good stage before it. See `docs/lines.md`.
- `on_item_error: "ignore"` makes a `for_each` stage optional: the run goes on even when every item failed.
- An assistant can change a line or an automation rule by sending only the change: `automation.preflight` and `automation.save_rule` accept `edits` (exact text, value, insert or remove at a path) against the exact version it read. A version that changed meanwhile is refused. The approval still covers the complete result. `source_workspaces.apply_patch` accepts `edits` too. See `docs/assistants.md`.
- `lines.compare` shows exactly what is different between two lines, field by field.

### Changed

- The brand list for social accounts comes from the accounts you connected; no brand is built in. The default brand id is `main`.
- Approval requests for a line or a rule show every changed field with the text before and after it, in Telegram and in the conversation. What does not fit is counted and named.
- Line, plan, rule, review and run tools over MCP answer short by default: names, states and sizes. `stage_id`, `path`, `offset` and `length` read one part; `include` adds a whole one (`lines.get` and `automation.get_plan`: `definition`; `runs.get`: `vars`, `outputs`, `timeline`; `automation.preflight`: `definition`, `receipt`). REST answers are unchanged.
- MCP refuses unknown argument names and values outside the published schema, and says what is allowed. Before, they were dropped or passed on in silence.
- `runs.start` over MCP refuses a start without an input that every run reads (`allow_missing=true` starts anyway) and can take its inputs from a rule with `automation_id`.
- The largest line definition is a setting (Settings > Limits, 160 KiB as before, up to 512 KiB), and the refusal names the largest stages.
- When a container job fails and an earlier stage corrects it, that stage now receives what the job printed (all findings, secrets removed) and not only the execution error.
- `runs.start` over MCP answers with `job_id`, `accepted` and `next_step`, and no longer sends every stage output back (`verbose=true` still does).
- `lines.list` and `runs.list` over MCP return short summaries. Line definitions come from `lines.get`; stage outputs and the full timeline from `runs.get` with `verbose=true`.
- `.env.example` now binds to `127.0.0.1`, as the README describes. Set `LYNEWRIGHT_BIND=0.0.0.0` if you need other machines to reach a manual install.
- The README lists what an assistant can and cannot do over MCP.

### Fixed

- Boxes in windows and in the line editor keep the cursor and the text after every letter.
- The dashboard locked the id of a new line after its first letter, so a line could not get its own id there.
- Docker Compose switched automation rules off with a fixed value, so scheduled lines never started. They are now on; `LYNEWRIGHT_OPERATOR_AUTOMATION_ENABLED=0` stops them.
- Telegram was off after a manual install and on after the installer. It is now on in both; nothing contacts Telegram until you connect a bot.
- A `for_each` stage that repeats one request as spare tries no longer sends an alert, or ends its run as `done_with_errors`, when a spare try fails and another one succeeds. If every try fails, one alert is sent.
- The dashboard proxy follows the API and MCP containers when a restart gives them a new address. Before, `/mcp` answered 502 until the proxy was reloaded.
- One slow MCP tool no longer keeps every other MCP call waiting. Up to four reads run side by side; changes still run one at a time.
- Messages a line sends straight after an MCP call are delivered. They were lost without an error when no other step came first.
- `reviews.list_superseded` no longer reads the full history of every finished run.
- Listing lines or runs over MCP could use up the MCP server's memory on an installation with many lines.
- Server read tools (`vps.files.list`, `vps.files.read`, `vps.files.search`, `vps.logs.tail`) were refused over MCP when an optional value was left out.
- An asynchronous native operation works when its integration names its own active states (for example `accepted` or `pending`). Before, the step failed at once unless the list contained `processing`.
- The first version of a corrected result is never taken for a newer one when the server's clock is set back.
- Pillow 13 replaces versions 11 and 12, which had published security advisories.
- Updated `vite` and `parse5` in the dashboard, which had published security advisories.
- The sign-off check no longer fails every pull request on GitHub's merge commit, or Dependabot's own commits.
- The CI secret scan can read pull request commits.
- Test commands in the README and CONTRIBUTING install the local packages and set `PYTHONPATH`.
