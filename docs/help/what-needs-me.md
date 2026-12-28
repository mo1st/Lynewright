---
id: what-needs-me
title: What needs me now
summary: Where to look for things waiting for you, and where to answer them.
order: 10
keywords: waiting, attention, pending, review, todo, overview, status, health, ok, everything, notification, telegram
---

## What to do

1. Open **Overview**. It lists reviews, failed runs and problems that need a person.
2. Check the project name at the top. Each project has its own list, so an empty page can simply mean the wrong project. See [projects](help:projects).
3. Answer each item in the place it asks for:
   - **Reviews** page: open it, look at the item, then choose Approve or Reject.
   - **Telegram**: some lines can only be answered there. Find the message in your linked chat and tap a button.
   - **Assistant prompt**: a request made while you were chatting with an assistant. See [approvals](help:approvals).
4. For a failed run, open it in **Runs** and read [a run failed](help:run-failed).

## Ask your assistant

Ask "Is everything OK?". The `health.status` tool answers that. Ask "What is waiting for me?" and the assistant can list reviews, and approval requests with `approvals.list`.

## Why it works this way

Lynewright stops and waits wherever a person has to decide, such as before something is published. It does not guess for you. Nothing is approved just because you did not answer: a request that runs out of time has to be asked again.

A line that is **held** also waits on purpose. It starts no new work until somebody releases it. Held items show a "Held" label and the reason.

If you expected a result and nothing is waiting, look in **Runs** for a failed or held run, then check that the scheduled rule is still switched on.
