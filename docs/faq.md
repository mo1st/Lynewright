# Questions and problems

**Questions**

- [What is a line, a run, an integration?](#what-is-a-line-a-run-an-integration)
- [Do I need an AI key?](#do-i-need-an-ai-key)
- [Do I need to write code?](#do-i-need-to-write-code)
- [Is it free, also at work?](#is-it-free-also-at-work)
- [Where is my data?](#where-is-my-data)
- [Can I open it from my phone or another computer?](#can-i-open-it-from-my-phone-or-another-computer)
- [Can I use only the Gemini or ChatGPT app?](#can-i-use-only-the-gemini-or-chatgpt-app)
- [Can it run on a schedule?](#can-it-run-on-a-schedule)
- [Can an assistant approve things for me?](#can-an-assistant-approve-things-for-me)
- [How is it different from n8n and similar tools?](#how-is-it-different-from-n8n-and-similar-tools)

**Problems**

- [The installer stops with a message](#the-installer-stops-with-a-message)
- [The page does not open](#the-page-does-not-open)
- [I lost the password](#i-lost-the-password)
- [I do not see a line that should be there](#i-do-not-see-a-line-that-should-be-there)
- [A run asks for an output that an earlier stage did not produce](#a-run-asks-for-an-output-that-an-earlier-stage-did-not-produce)
- [A run failed](#a-run-failed)
- [A run waits and nothing happens](#a-run-waits-and-nothing-happens)
- [My assistant cannot connect](#my-assistant-cannot-connect)
- [Nothing here helps](#nothing-here-helps)

## Questions

### What is a line, a run, an integration?

| Word | Meaning |
|---|---|
| **Line** | A list of steps that you can run again and again |
| **Run** | One time that a line was started, with the result of every step |
| **Stage** or **step** | One thing in a line: call a tool, ask a person, sort data, send a message |
| **Integration** | A connection to a tool, for example a web API or a program |
| **Operation** | One thing that an integration can do |
| **Review** | A step where the run stops and asks a person |
| **Project** | A separate space with its own lines, runs and connections |

### Do I need an AI key?

No. AI is one tool among others. Lines, reviews, schedules and most integrations work without it. You need a provider only for steps that use AI, and you choose it in **Settings → AI providers**.

### Do I need to write code?

Not for lines: you build them in the dashboard, copy an [example](examples.md), or ask a connected assistant. A bigger line is a text in JSON. You need code only for a tool that has no API and that nobody has connected yet.

### Is it free, also at work?

Yes. The licence is the [AGPL](../LICENSE). You may use, change and share it. If you change it and let other people use it over a network, offer them your changed source.

### Where is my data?

On the machine where you installed it, in one Docker volume. Nothing is sent anywhere except to the tools and services that you connect. The dashboard loads its typeface from Google Fonts; without that connection it uses a font of your computer.

### Can I open it from my phone or another computer?

By default only the same computer can open it. To change this:

1. Put a program in front that gives HTTPS (a TLS proxy such as Caddy, nginx or a secure tunnel) and passes on to port 8080.
2. Set `LYNEWRIGHT_PUBLIC_URL` in `.env` to your HTTPS address.
3. If that program runs on another machine, also set `LYNEWRIGHT_BIND=0.0.0.0`.
4. Run `docker compose up -d` in the install folder.

Do not open it to the internet without HTTPS. If you only want to answer reviews on your phone, [Telegram](telegram.md) is simpler and needs none of this.

### Can I use only the Gemini or ChatGPT app?

Yes, for daily work. Installing it takes one command, once, and giving it an HTTPS address is also done once. You or somebody who helps you can do that. After that you can start lines, follow them, make new ones and ask why something failed by chatting. What still needs you is the approval: in the chat, on Telegram or in the dashboard, as each line says. [Connect an assistant](assistants.md) has the steps and the limits of each app.

### Can it run on a schedule?

Yes, with [automation rules](automation-rules.md): every day at a time, every hour, after an event, or when a condition becomes true.

### Can an assistant approve things for me?

Only where you allow it. Each line says who decides: the dashboard, the dashboard or an assistant, or Telegram. An assistant also needs the permission for it. Every decision is recorded with who made it.

### How is it different from n8n and similar tools?

Those have far more ready connectors and a visual canvas. Lynewright puts the control first: reviews, limits for assistants, lists with retry per item, and tools that are signed and kept apart. See [How it compares](../README.md#how-it-compares).

## Problems

### The installer stops with a message

| Message | What to do |
|---|---|
| Docker Compose, Podman Compose, or podman-compose is required | Install [Docker](https://docs.docker.com/get-started/get-docker/) or Podman and start it. On Windows, switch on the WSL connection in Docker Desktop |
| Windows is not supported directly | Open your WSL window and run the command there |
| refusing to install as root | Use your normal account |
| refusing to overwrite existing path | The folder `~/lynewright` has something else in it. Set `LYNEWRIGHT_DIR` to another folder |
| permission denied, about the Docker socket | Your account may not use Docker yet. See [Docker's steps for Linux](https://docs.docker.com/engine/install/linux-postinstall/) |

### The page does not open

1. In the install folder, run `docker compose ps`. The services `api`, `mcp` and `dashboard` should be running.
2. If one is not, run `docker compose logs --tail 100 api` and read the last lines.
3. If another program uses port 8080, set another `LYNEWRIGHT_PORT` in `.env` and run `docker compose up -d`.

### I lost the password

The first password is in the file `.env` in the install folder, as `LYNEWRIGHT_BOOTSTRAP_PASSWORD`. It works as long as you did not change the password in the dashboard. Another administrator can set a new one under **Settings → Users**.

### I do not see a line that should be there

Look at the **Project** box at the top left. Each project has its own lines.

### A run asks for an output that an earlier stage did not produce

A step reads a value that is not there. Most often a start value is missing or has another name. Press **Start run** and look at the names in the box. A value that may be missing gets a question mark: `{{run.vars.note?}}`.

### A run failed

Open **Runs** and choose it. The card at the top says which step failed, why, and what to do. Repair the cause, then retry only that step: the finished steps are kept. The **Help** page in the dashboard has more.

### A run waits and nothing happens

It waits for a person. Open **Reviews**. If the line is set to Telegram, the question is in your chat. A run can also be on hold: then its page says who held it and why.

### My assistant cannot connect

Assistants on the web need a public HTTPS address; they cannot reach `localhost`. Programs on the same computer can use `http://127.0.0.1:8080/mcp`. [Connect an assistant](assistants.md) has the steps.

### Nothing here helps

[Support](../SUPPORT.md) says where to ask, and what to send.
