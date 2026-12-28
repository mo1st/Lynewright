# Make it yours

Lynewright is a general engine: steps, reviews, files, schedules and permissions. It is not tied to one kind of result, such as videos, books or reports. What a line makes is decided by the integrations you connect and the lines you write, and all of it can be changed.

## Without writing code

| You want to change | Where |
| --- | --- |
| What is made, and in which steps | Your [lines](lines.md). See the [examples](examples.md) |
| Which tools do the work | [Integrations](integrations-howto.md): connect an API, an MCP server or a command-line tool by describing it in a file |
| When it runs | [Automation rules](automation-rules.md): a schedule, an event or a condition |
| Who decides, and where | Review stages, and `review_by` in the line: the dashboard, an allowed assistant or [Telegram](telegram.md) |
| How failures are handled | `auto_retry`, `on_item_error` and `on_content_failure` in the line |
| What a person may ask for in plain words | `platform.creations`: your own kinds of result, each with its rule and fields ([how](lines.md#making-a-new-result-on-request)) |
| How a finished result can be corrected | The `corrections` block of a line ([how](lines.md#correcting-a-finished-result)) |
| Which AI writes, and what happens when it is not available | **Settings → AI providers**: your providers and their order. A line without an AI step needs none |
| What an assistant may do | **Settings → External assistants**: permissions for each connection |
| Time limits and resource limits | **Settings → Limits** and **Settings → Resource limits** |
| Separate areas of work | Projects: make one with `POST /api/tenants/{tenant_id}/projects`, choose the default under **Settings → Projects** |

Files of any type can be uploaded, kept and passed from one step to the next: documents, tables, pictures, sound, video, archives or your own format. The words for things are yours too: stage names, variables, the `kind` of a stored picture, and the fields of your data are free.

## Leave out what you do not need

What belongs to one kind of work is not used until you set it up:

- **Social publishing** and **Buffer** send approved results to social accounts. The account page is part of Lynewright, and does nothing until you connect an account.
- **Asset search**, **Asset library** and **image checks** find, keep and check pictures.
- **AI writer**, **JSON feed** and **packager** are small general tools.
- **Demo lines** show the engine. Set `LYNEWRIGHT_DEMO=0` in `.env` to start without them.

Leave an integration disabled, or disable it under **Integrations**, and its operations are not offered to lines or assistants.

## With a little code

Use the smallest one that does the job:

1. **You have an API with a specification:** import it as an [OpenAPI integration](integrations/openapi.md).
2. **You have an MCP server:** [connect it](integrations/mcp.md).
3. **You have a command-line program in any language:** [wrap it](integrations/cli-wrapper.md). Copy [templates/cli-wrapper](../templates/cli-wrapper/README.md).
4. **You need your own logic:** write a [Python package](integrations/native.md). It runs in its own container.
5. **Another service should start work here:** receive its events with a [webhook](integrations/webhook.md).

An integration can live in your own repository. You do not have to change Lynewright, so updates stay easy.

## Change Lynewright itself

The whole source is here, under the [AGPL-3.0](../LICENSE): you may use, change and share it, also commercially. If you change it and let other people use it over a network, offer them your changed source.

| Part | Where |
| --- | --- |
| Engine and API | `backend/app/services/line_engine.py`, `backend/app/routers/` |
| Bundled integrations | `backend/app/integrations/`: one folder each, a good pattern to copy |
| Dashboard | `frontend/src/`; every colour and size is in `frontend/src/styles/tokens.css` |
| Help pages | `docs/help/`: plain text files, shown in the dashboard and to assistants |

[CONTRIBUTING.md](../CONTRIBUTING.md) shows how to run it and its tests.
