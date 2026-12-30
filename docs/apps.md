# Apps

An **app** is a program that Lynewright sets up, builds and runs for you: a small website, a booking form, a tool from GitHub, a program that works in the background. You do not write a container file or a wrapper. You look at a plan, say yes, and open the app.

- [What you need](#what-you-need)
- [Connect a computer](#connect-a-computer)
- [Start from an idea](#start-from-an-idea)
- [Add a project from GitHub](#add-a-project-from-github)
- [Use an app in a line](#use-an-app-in-a-line)
- [Keep it running](#keep-it-running)
- [Who can open it](#who-can-open-it)
- [Languages](#languages)
- [What an app may do](#what-an-app-may-do)
- [With an AI assistant](#with-an-ai-assistant)
- [What does not work](#what-does-not-work)

## What you need

Lynewright itself runs on Linux, macOS and Windows. Apps need one computer with **Linux, or Windows with WSL**. It can be the same computer. macOS alone is not enough.

On that computer: Podman 4.9 or newer, Python 3.12 or newer, and systemd. Ubuntu 24.04 has all three. The setup tells you what is missing and shows the command for it. The [Windows installer](../installers/README.md) does this part for you.

## Connect a computer

1. Open **Apps** and press **Connect a computer**.
2. Give it a name, copy the line and run it in a terminal on that computer. The code in it works once and only for a short time.
3. The page shows **Ready** when the computer has proven that apps are really closed off.

A computer runs the apps of the project in which you connected it. Tick **Also run the apps of the other projects in this workspace** if it should run those too.

The small program on that computer is the [app helper](../apphelper/README.md). It asks Lynewright for work. Lynewright never opens a connection to it, so no port has to be opened.

## Start from an idea

1. Open **Start** and write what you want in one sentence, for example "Customers can book a time, and I see the bookings".
2. Answer the questions. When a ready-made app fits, no AI is used.
3. Read what you would get and what it may reach. Press **Yes, make it**.
4. Lynewright builds it, starts it and tries it. Then press **Open it**.

Ready-made apps: a form with a private list, a website, a catalogue, a tracker with charts, a quiz or survey, a calculator, and a data service for other programs. Ready-made lines: watch a page, watch numbers, a daily summary, and a list to check. The menus are in English, Arabic, French, Spanish and German.

When nothing ready-made fits, an AI writes a small program, if you connected one under **Settings**. Nobody has read such a program before you. Lynewright only checks its form and tries it out, in the same closed container as every other app. If it has to be repaired, you are asked again.

To change an app later, write under **Change it** what should be different.

## Add a project from GitHub

1. Open **Apps**, press **Add an app** and paste the address of a public project.
2. Lynewright looks at the files and shows its plan: the language, how it starts, what it downloads and from where, and its limits. Sometimes it asks a question, for example which of two programs you want.
3. Under **Values, secrets and limits** you can change the plan. Passwords and keys are stored under **Credentials** and never appear in the plan. If you do not administer this server, its administrator must first allow a credential for your workspace: see [Credentials](users-and-sign-in.md#credentials-and-workspaces).
4. Press **Yes, build and start it**.

A Rails project gets a random secret key when you store none. Visitors then have to sign in again after a restart.

A plan is a good guess, not a promise. Some projects need a database or a setting that only their own guide explains. When the build fails, the app page shows the last lines of the log.

## Use an app in a line

Open the app and press **Use it in a line**. Its tools then appear in the line builder.

| The app is | Its tools come from |
|---|---|
| a web program with an OpenAPI description | the description |
| a web program without one | its routes, as a draft that you should check |
| a command-line program | its own help text. Every run gets a fresh container, and files go in and come out |
| a Python library | its functions, which you choose |

Each option of a program is a normal field in the step: a number, a choice, a yes or no. When a program ends with an error, the step fails and shows what the program wrote. This is also so for checkers that report a mistake with an error code.

A help text is written for people, so Lynewright can misread it. In our tests about 85 of 100 details were right for a program it had not seen before. Look at the tools before you switch them on. Commands that delete, sign in, update or start a server are switched off at first.

Changes that an assistant makes to the commands of a finished app wait for your yes, like a new version. The same goes for changes by a person who may not use the credentials of the app. Other changes count at once.

When a command changes, its tool stops working at once. Press **Use it in a line** again, look at it and allow it anew. The same goes for a tool whose inputs changed. A tool that you switched off yourself stays off.

## Keep it running

- An app that stops by itself is started again, after growing pauses. It also comes back after a restart of the computer.
- Its health is checked all the time. When it stays broken, or its computer is silent, Lynewright tells you.
- A **new version** is built while the old one runs. It takes over only after its health check. If it fails, the old one goes on.
- The last three versions are kept. **Go back to this one** starts an older one.
- An app with a data folder has a short break when it changes, because two copies must not write the same files.
- The data folder stays when you change the app. Lynewright does not back it up; include the computer in your own backup.

## Who can open it

| Choice | Who |
|---|---|
| **Only people of this project** (usual) | People open it with the button **Open it** |
| **Everyone with the address** | No sign-in to Lynewright. For ready-made apps, open the owner page and choose its password first |
| **Nobody, only lines use it** | It has no page |

When you change this, everybody has to open the app from the dashboard again. That, and the removal of a person from your workspace, takes a few minutes to arrive at the computer. A computer that cannot reach Lynewright keeps its open sign-ins until they end, after 8 hours at most (`LYNEWRIGHT_APP_SESSION_SECONDS`).

At first an app opens only on the computer that runs it. For phones and other people, put a web server with HTTPS in front: see [Opening apps in the browser](../apphelper/README.md#opening-apps-in-the-browser).

## Languages

Python, JavaScript and TypeScript (Node, Bun, Deno), Go, Rust, Java and Kotlin, PHP, Ruby, .NET, and plain web pages. A project with its own container file can use that instead. Its cache and `tmpfs` mounts (`RUN --mount=type=cache`) are left out: the build works without them, only slower. Text blocks (`<<EOF`), other mounts and `ADD` with an address or an archive are refused, and the message says what to use instead.

Another language is one settings file, without a change in the program: see [Languages](../backend/app/resources/app_recipes/README.md).

## What an app may do

- It runs without rights, in its own container, with limits for memory, processor and disk that you see in the plan.
- It has **no internet**, unless you allowed the exact addresses. It never reaches your home network, Lynewright or another app.
- Its packages are downloaded in one step and built in another. The first reaches only the package servers. The second reaches nothing.
- It never sees the keys of another app, or your sign-in.
- A key that you give it is replaced by `[hidden]` in its log and its answers. This is a help against accidents and no lock: a program that has a key can still pass it on in another form, for example compressed, encoded, split or very short.
- When the source or the plan changes, it needs your yes again. The question names what was changed, how the app starts, and what it may reach.

No container is perfect. Do not run a program that you believe to be harmful. The rules in detail: [design of apps](architecture/apps.md).

## With an AI assistant

A connected [assistant](assistants.md) can do the same: propose an app from a sentence or a project, change it, read its log, start and stop it. Building, deleting and accepting an idea always need a person. So does every request to an app that does more than read.

## What does not work

- Projects that need several containers at once, such as a program with its own database server.
- Programs with a window, phone apps, and programs that need a graphics card or a device.
- Private GitHub projects. Add their files by hand or through an assistant.
- Several builds at once on a small computer. They wait for each other until memory is free.
- Functions of Node libraries as tools. Python works.
- One part of a pnpm workspace, and Android or nightly Rust projects.
- The disk limit of an app is watched every minute, not enforced by the system. An app over its limit is stopped.

All limits for apps are in `.env.example`; those of one computer are in the [guide of the app helper](../apphelper/README.md#settings).
