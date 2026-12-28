---
id: runner-storage
title: Runner not connected, or storage full
summary: What to do when the part that does the work stops answering or runs out of space.
order: 50
keywords: runner, container, not connected, offline, disk, space, storage, full, server, health, stopped, integration
---

## Runner not connected

A runner is the separate program that does an integration's work. If it stops answering, lines that need it fail.

1. Ask your assistant "Is everything OK?" (`health.status`).
2. Open **Integrations** and look at the runner status. "Stale" or "Not connected" tells you which one is down.
3. Restart it on the server, or ask the person who manages the server. A restart of the whole service also reconnects it.
4. Once it shows **Connected**, retry the failed stage.

Heavy manual work on the server can make a healthy runner look dead. Check the runners after such work.

## Storage full

Signs: a job fails a few seconds after it starts, or the message mentions disk space or storage.

1. Do not keep retrying. Each attempt fails the same way.
2. Put scheduled lines on hold. See [changing things safely](help:changing-safely).
3. Remove old results you no longer need, or ask the person who manages the server to free space.
4. Release the lines and retry.

## Why it matters

A stopped runner or a full disk stops every line that depends on it, not only one. That is why it is worth checking first when several unrelated runs fail at about the same time.

Never delete files on the server that you do not recognise. Ask first.
