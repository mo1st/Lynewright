---
id: changing-safely
title: Changing a line or rule safely
summary: Hold first, change only what you need, check, and know how to go back.
order: 70
keywords: change, edit, update, line, rule, schedule, hold, pause, release, rollback, undo, revert, preflight, promote, version
---

## What to do

1. **Hold the line** if it runs on a schedule and you do not want a run in the middle of your change. New runs are still created, but they wait.
2. Ask your assistant for the change in plain words, for example "change the closing sentence in this line". It does not need to send the whole line again: `automation.preflight` and `automation.save_rule` accept small edits.
3. Let it run the check (preflight) before anything is saved. If the check is blocked, read the reason and fix that first.
4. Approve the exact change when asked. See [approvals](help:approvals).
5. Try it once before trusting the schedule.
6. **Release** the hold.

## Going back

- A promoted line can be rolled back (`automation.rollback_promotion`). Ask the assistant to return to the previous version.
- A rule keeps its history (`automation.rule_history`). Ask to restore what it was.
- Note which version worked before you change anything.

## Why this order

A saved change makes a new version; it does not edit a run that already started. Approvals are tied to one exact version, so editing after you approve means approving again.

Change one thing at a time. If the next run fails, you then know what caused it.

## Deleting

Deleting a line needs its own approval and is not a way to pause it. Use a hold to pause. Run history and saved files are kept when a line is deleted, but the line itself is gone.
