---
id: apps
title: Apps, and starting from an idea
summary: Turn a sentence or a GitHub project into a running app, and what to do when it does not start.
order: 15
keywords: app, apps, idea, start, build, language, github, project, website, form, booking, helper, computer, version, crash, log, wrapper, command
---

## What to do

1. **Connect a computer once.** Open **Apps**, press **Connect a computer** and run the line it shows. The computer needs Linux, or Windows with WSL.
2. **Start.** Write what you want under **Start**, or press **Add an app** under **Apps** and paste the address of a public GitHub project.
3. **Read the plan and say yes.** It names the language, what is downloaded, what the app may reach, and its limits.
4. **Open it**, or press **Use it in a line** to use its tools as steps.

## When it does not work

- **It waits.** A build waits until enough memory is free. Stop an app that you do not need.
- **Not enough memory.** Running apps use what is there. Stop one, or give this app less memory under **Values, secrets and limits**.
- **It ended by itself.** Read the log on the app page. Often a value or a key is missing: add it under **Values, secrets and limits** and build again.
- **A new version failed.** The old one goes on. Repair the files, or press **Go back to this one** at an older version.
- **The computer does not answer.** Switch it on and check its network. Apps come back by themselves.

An assistant uses `ideas.start` or `apps.create`, then `apps.get`. Building, accepting and deleting always need a person.
