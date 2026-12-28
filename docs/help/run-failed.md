---
id: run-failed
title: A run failed
summary: Find out why, then retry one stage or continue without starting again.
order: 30
keywords: failed, failure, error, broken, retry, rerun, restart, continue, stuck, diagnose, stage, run, why
---

Many steps start again by themselves after a passing fault, with growing pauses. A failure message comes when no try is left.

## What to do

1. Open **Runs**, choose the failed run and open the stage marked as failed. Read its message.
2. Or ask your assistant "Why did this run fail?". The `runs.diagnose` tool explains each stage and suggests why it is stuck.
3. Fix the cause first:
   - Providers or limits: see [AI providers](help:ai-providers).
   - "Runner not connected" or no disk space: see [runner and storage](help:runner-storage).
   - A sign-in problem with a social account: see [publishing](help:publishing-accounts).
4. Then use the smallest repair that works:
   - **Retry** the failed stage. Finished stages are kept, so you do not pay for them twice.
   - If you had to change the line, ask the assistant to start a new run that **continues from** the failed one (`runs.start` with `continue_from_run_id`). Earlier stages must be unchanged.
   - Start a completely new run only if the earlier results are wrong.

If the run worked but you do not like its result, ask your assistant to correct it. Lines that allow this keep the good parts and ask you again before publishing.

## Be careful with publishing

If a publish step ended with an unknown result, check the social account before trying again. Retrying blindly can post the same thing twice. Ask the assistant to reconcile the publication first.

## Why not just start again

Every new run repeats all stages. That costs time and AI calls, and may give a different result from the one you already liked.

## If it keeps failing

Put the line on hold so that scheduled rules do not create more failed runs, fix the cause, then release it. See [changing things safely](help:changing-safely).
