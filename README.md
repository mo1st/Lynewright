<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wordmark-dark.svg">
    <img src="docs/assets/wordmark-light.svg" alt="Lynewright" width="360">
  </picture>
</p>

# Lynewright

**Do not build everything from scratch. Find projects that already exist on GitHub, join several of them with your APIs and AI models in one workflow, and approve the important steps yourself. Self-hosted. Control it from a dashboard, or just by chatting in the Gemini or ChatGPT app.**

[![Licence: AGPL v3+](https://img.shields.io/badge/licence-AGPL--3.0--or--later-blue)](LICENSE)
[![Self-hosted](https://img.shields.io/badge/self--hosted-yes-success)](docs/getting-started.md)
[![MCP server](https://img.shields.io/badge/MCP-server-purple)](docs/assistants.md)
[![Status: early release](https://img.shields.io/badge/status-early%20release-orange)](#project-status)

[Get started](docs/getting-started.md) · [Combine projects](docs/combine-projects.md) · [Demos](docs/demos.md) · [Example lines](docs/examples.md) · [All guides](docs/README.md) · [Questions and problems](docs/faq.md)

https://github.com/user-attachments/assets/245ce966-892c-4483-9f6f-133877fdfbc4

*The idea in 65 seconds, with music and no speech: instead of building everything yourself, you join projects that already exist, and you keep the last word. The orchard, Grandma's letters and the tea shop are examples; you connect the tools.*

![Short film of a demo: a line checks web pages, keeps the slow ones, waits for a person, and finishes after the approval.](docs/assets/screens/demo.gif)

*A demo that comes with Lynewright: check some pages, keep the slow ones, ask a person, tell the result.*

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/mo1st/Lynewright/main/install.sh | sh
```

It works on Linux, macOS and Windows (inside WSL) with Git and Docker or Podman. If you do not use a terminal, there is a [file to double-click](installers/README.md) for Windows and a file with one short Terminal line for the Mac; both are new, so tell us when something goes wrong. You can read the [installer](install.sh) first. It makes a private admin password, starts everything on your own machine and prints the address. [Get started](docs/getting-started.md) goes on from there, step by step. No account, no cloud and no AI key are needed.

## From an idea to a working app

Write one sentence, for example *"Customers can book a time, and I see the bookings"*. Lynewright asks a few questions, shows what you would get, and after your yes it builds the app, starts it and tries it. For common wishes a ready-made app is used, and no AI is needed.

| | What you get |
|---|---|
| **Projects in many languages** | Paste the address of a GitHub project in Python, JavaScript, Go, Rust, Java, PHP, Ruby or .NET. Lynewright finds out how to build and start it, and shows you the plan first. Another language is one settings file |
| **Closed off from the start** | Each app runs without rights in its own container, with fixed limits and no internet unless you allow an address. Your yes is tied to the exact source and plan |
| **Little to write** | The tools of a command-line program, a Python library or a web API are made from its own description, as normal form fields. You look at them and switch them on |
| **Kept running** | An app that crashes starts again. A new version takes over only when it is healthy; otherwise the old one goes on. You see its state, its log and its older versions |

Apps need one computer with Linux, or Windows with WSL. [Apps](docs/apps.md) shows every step, and also [what does not work](docs/apps.md#what-does-not-work).

## Many projects, one goal

Somebody has probably already built each part of what you need. One project studies a market, another checks websites, a third makes pictures. The hard part is to find them and to make them work together. That is what Lynewright is for.

![One goal, several projects: market search, website check, texts, pictures, your approval and the launch of the ads in one line. A second line reads the results every day, finds weak ads and asks before it stops them.](docs/assets/combine-projects.svg)

1. **Find.** Tell your AI assistant the goal. Through Lynewright it searches GitHub for projects that can do the missing parts, and compares their licence, activity and purpose.
2. **Connect.** A web API, an MCP server, a command-line program or a Python package becomes a tool. The project itself stays as it is.
3. **Join.** Put the tools in one line. The result of one project goes to the next, also files, with your rules, an AI model or a person in between.
4. **Change.** Replace one project without touching the others. Use the same parts again for another goal.

| Goal | Projects that can work together |
|---|---|
| **Launch and advertise a product** | study the market → check your website → write the texts → make the pictures → **you approve** → start the ads → watch them and stop the weak ones |
| **Watch competitors and act** | see a new price → read the page → compare it with your offer → **you decide** → post it and send the newsletter |
| **Answer customers in their language** | take the message → translate it → draft an answer → **you approve** → send it back translated |
| **From a pile of paper to clean books** | keep the scans → read the tables → check the sums → **you approve each one** → record it |
| **Keep your software safe** | list your projects → look for known holes → keep the serious ones → **you choose** → open a task |

[Combine projects](docs/combine-projects.md) names real open-source projects for each of these goals, and says honestly how much work a connection is: from importing one file to writing a small wrapper.

## Control it from the Gemini or ChatGPT app

**After the install you never need a command line.** Connect Lynewright once to the assistant you already use. Then write what you want, in your own words:

> **You:** What can Lynewright do for me?
>
> **You:** Find a project on GitHub that can translate our texts, and tell me how to connect it.
>
> **You:** Start the page check and tell me what is slow.
>
> **You:** Make a new line that reads our status feed every morning and writes to me only when something is wrong.
>
> **You:** Why did last night's run fail? Repair it and go on from that step.

The assistant finds the right line, starts it, follows it and explains the result. It asks before it makes or changes a line, and it can approve a result for you only where you allow that. You can also answer with one tap in [Telegram](docs/telegram.md) or in the dashboard.

| App | Where it works |
|---|---|
| **Gemini** | Connect it once on the web, then use it on the web and in the phone app |
| **ChatGPT** | On the web, with a Business, Enterprise or Edu plan |
| **Claude, Codex and other MCP clients** | See [Connect an assistant](docs/assistants.md) |

Two things to know. The app must be able to reach your Lynewright, so it needs a public HTTPS address ([how](docs/faq.md#can-i-open-it-from-my-phone-or-another-computer)). And Google and OpenAI decide which plans, countries and languages may add such an app; [the guide](docs/assistants.md) has their current rules.

## Contents

- [From an idea to a working app](#from-an-idea-to-a-working-app)
- [Many projects, one goal](#many-projects-one-goal)
- [Control it from the Gemini or ChatGPT app](#control-it-from-the-gemini-or-chatgpt-app)
- [How it works](#how-it-works)
- [Many projects on one server](#many-projects-on-one-server)
- [Why Lynewright](#why-lynewright)
- [See it](#see-it)
- [What you can build](#what-you-can-build)
- [What an AI assistant can do](#what-an-ai-assistant-can-do)
- [Make it yours](#make-it-yours)
- [Guides](#guides)
- [How it compares](#how-it-compares)
- [Project status](#project-status)
- [Contribute](#contribute)

## How it works

1. **Connect your tools.** A web API, an MCP server, a command-line program or a Python package becomes an *integration*. Each one declares what it can do.
2. **Put the steps in order.** A *line* is a list of steps. A step calls a tool, repeats a tool for every item in a list, sorts or filters data, asks a person, or sends a message.
3. **Run it, and decide.** Start a line by hand, on a schedule, after an event, or from your assistant. It stops where you want a person, keeps the result of every step, and goes on after a restart.

This is a complete line. It asks a person and then sends a message:

```json
{
  "stages": [
    {
      "id": "ask",
      "kind": "gate:review",
      "items_template": [{"id": "task", "label": "{{run.vars.task}}", "caption": "Is this ready?"}]
    },
    {
      "id": "tell",
      "kind": "notify",
      "message_template": "Approved: {{run.vars.task}}"
    }
  ]
}
```

[Get started](docs/getting-started.md#5-make-your-first-line) shows how to run it in the dashboard.

## Many projects on one server

Projects from different people should not be able to break each other. Lynewright takes care of three things:

![Lynewright in the middle, with the lines, the results and the encrypted keys. Around it, each tool in its own container with its own limits. One tool has failed: its step waits and tries again, and the other tools go on.](docs/assets/isolation.svg)

| | What Lynewright does |
|---|---|
| **Isolation** | An installed package runs in its own container. It has no internet unless its catalogue entry allows it, no access to the database, and it gets only the keys that you connected to it. Programs built from source are kept apart in the same way |
| **Resources** | Each of these containers has a fixed limit for memory, processor and processes. You set how many items of a list run at the same time, how long a step may take, and how many Codex calls a day are allowed. A tool that is full makes its step wait, not fail |
| **Errors** | A passing fault is tried again after a pause. One bad item does not stop the list. After a restart, runs go on. If a person is needed, you get the reason and a **Retry** button, and the finished steps are kept |

[Isolation, resources and errors](docs/isolation-resources-errors.md) explains each point, with a table of what happens when something goes wrong. It also says [what is missing](docs/isolation-resources-errors.md#what-is-missing).

## Why Lynewright

- **Nothing twice.** Use projects that already exist, and connect each one only once. Every line of the project can use it.
- **A person stays in charge.** A review step pauses the run until someone approves or rejects. Text, pictures, video and PDF files are shown in place, and [Telegram](docs/telegram.md) can tell you that a question is waiting.
- **Safe for AI assistants.** Claude, ChatGPT, Gemini or any other MCP client can start and follow your lines. You choose what each one may do, and every action is recorded.
- **Made for long lists.** Run a step for hundreds of items with a limit on how many at once, see the result of each, and retry only the ones that failed.
- **Hard to break.** Runs survive restarts. A step that meets a passing fault can try again by itself. You can hold a run or a line, repair the problem, and go on from the same step.
- **Careful with software.** Signed catalogue entries, a record of where each integration came from, and separate containers for installed packages. Stored passwords and keys are encrypted.
- **Free and yours.** Open source under the AGPL, with no paid edition. Everything runs on your own computer or server.

## See it

| | |
|---|---|
| ![The overview page: what waits for you, across all projects.](docs/assets/screens/overview.png) | ![The review page: three slow pages with a reason for each, and the buttons Approve and Reject.](docs/assets/screens/review.png) |
| **Overview.** What waits for you, what failed and why. | **Reviews.** See the result, then approve or reject it. |
| ![A line page with its four steps and its list of runs.](docs/assets/screens/line.png) | ![A run with one failed item out of three, and the button Retry failed items.](docs/assets/screens/items.png) |
| **Lines.** The steps, the tools behind them, and every run. | **Items.** One of three failed: retry only that one. |

The dashboard works on a phone, with a keyboard, and in a light and a dark theme. [Demos](docs/demos.md) explains the demo lines and shows more pictures.

## What you can build

Lynewright is not made for one kind of result. What a line makes is decided by the tools you connect and the steps you write.

| Use | Example line |
|---|---|
| **Website checks and SEO audits** | list the pages → check each one → keep the weak ones → a person reviews → save the report |
| **Monitoring and alerts** | read a status feed every hour → keep what is serious → send a message |
| **Data work (ETL)** | fetch from an API or a file → clean and sort → check → load into your database |
| **Documents and invoices** | collect files → read the fields → a person reviews the exceptions → send to your accounting system |
| **Reports and research** | collect facts → write a draft with your AI provider → review → pack it with its sources |
| **Shops and catalogues** | find products → fetch details for each → review the drafts → add the approved ones |
| **Pictures, sound and video** | prepare the text → make the media with your tools → review → publish |
| **Open-source tools** | find several projects → use them together in one line, from one dashboard ([goals and projects](docs/combine-projects.md#goals-and-projects-that-fit)) |

Most of these need tools that you connect yourself. [Example lines](docs/examples.md) has complete lines to copy, and says what each one needs.

## What an AI assistant can do

Lynewright has a built-in [MCP](https://modelcontextprotocol.io/) server. That is how Gemini, ChatGPT, Claude, Codex and other clients control it ([how to connect](docs/assistants.md)).

| Area | What an assistant can do |
|---|---|
| Lines and runs | list and read lines; start, cancel and diagnose runs; hold and release; retry a failed step; delete a line (with approval) |
| Reviews | read what waits; decide only where the line allows it |
| Planning | draft and check a line; create it and switch it on (each with approval); manage [automation rules](docs/automation-rules.md) (changes with approval) |
| Tools | search GitHub for public projects and inspect one; prepare an API or MCP connection; install signed catalogue entries; build and run supported software (with approval) |
| Apps | propose an app from a sentence or a GitHub project; read its state and log, start and stop it; build, change or delete it (with approval) |
| Files | upload and download files; change a separate copy of stored source code |
| Publishing | publish to connected social accounts, where that is set up |
| Your server | off by default. Read listed files, logs and services; with [managed mode](docs/vps-control.md) also change listed files and restart listed services (each with approval) |

Each connection has only the permissions you give it. "With approval" means that a person must say yes, in the assistant's own window or on Telegram.

**What it cannot do:** it has no shell and cannot run a command of its own on your server. It cannot manage users or read stored passwords and keys. Apps need a connected computer with Linux or WSL. The older source tools (`source_builds.*`) build only single-package npm projects. Programs without MCP can use the REST [automation plans API](docs/automation-plans-api.md).

## Make it yours

- **Without code:** the lines and their steps, the tools, the schedules, who approves and where, the AI provider (or none), permissions and limits.
- **With a little code:** connect any API, MCP server, command-line program or Python package. It can live in your own repository. There are [starter projects](templates/starters/README.md), a [test kit](testkit/README.md) and [catalogue tools](catalogue/README.md).
- **All of it:** the whole source is here. Change the engine, the dashboard or the bundled integrations.

[Make it yours](docs/make-it-yours.md) shows where each of these is.

## Guides

| I want to... | Read |
|---|---|
| install it and make my first line | [Get started](docs/getting-started.md) |
| turn an idea or a GitHub project into a running app | [Apps](docs/apps.md) |
| see what it does | [Demos](docs/demos.md) |
| copy a complete line | [Example lines](docs/examples.md) |
| know every kind of step | [Production lines](docs/lines.md) |
| find projects and join them | [Combine projects](docs/combine-projects.md) |
| connect a tool | [Integrations](docs/integrations-howto.md) |
| control it from Gemini, ChatGPT or Claude | [Connect an assistant](docs/assistants.md) |
| start lines on a schedule or an event | [Automation rules](docs/automation-rules.md) |
| get questions on my phone | [Telegram](docs/telegram.md) |
| know what happens when a tool fails or needs too much | [Isolation, resources and errors](docs/isolation-resources-errors.md) |
| solve a problem | [Questions and problems](docs/faq.md) |

[All guides](docs/README.md) has the full list, with security, runners and the known limits.

## How it compares

[n8n](https://n8n.io/), [Activepieces](https://www.activepieces.com/), [Windmill](https://www.windmill.dev/) and [Dify](https://dify.ai/) are excellent, mature builders with large libraries of ready connectors. **Choose one of them** if you want hundreds of ready connectors or a drag-and-drop canvas.

**Choose Lynewright** if you want to join whole projects that are not in any connector library, and if the important part is the control: a person who approves, an assistant with clear limits, lists where single items can fail and be retried, and tools that are signed and kept apart. You connect the tools yourself, and everything stays on your machine.

## Project status

Lynewright is an **early release**. The tests run on every change, and so does the one-line install, but it is new: expect rough edges, and changes between versions. The [changelog](CHANGELOG.md) lists what is new and [known limits](docs/integrations/known-limits.md) says what is missing.

The bundled catalogue is a development example with placeholder addresses. For real signed installs, host your own; the [catalogue guide](docs/integrations/catalogue.md) shows how.

## Contribute

Reports, questions, lines and integrations are all welcome. [Open an issue](https://github.com/mo1st/Lynewright/issues) when something breaks or is unclear. [CONTRIBUTING.md](CONTRIBUTING.md) shows how to run the project and its tests, [SUPPORT.md](SUPPORT.md) where to ask, and [SECURITY.md](SECURITY.md) how to report a security problem in private.

## Licence

[GNU AGPL v3 or later](LICENSE). You may use, change and share Lynewright, also at work. If you change it and let others use it over a network, offer them your changed source. Contributions are accepted under the DCO; see [CONTRIBUTING.md](CONTRIBUTING.md).

## Licences by folder

The core application at the repository root is licensed under AGPL-3.0-or-later. The integration starters in `templates/starters/` and catalogue tooling in `catalogue/` are each licensed under Apache-2.0; every catalogue artifact keeps the licence stated by its own entry.
