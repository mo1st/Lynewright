---
id: planning-a-line
title: Creating a new line with an assistant
summary: The steps from an idea to a line that is ready to run.
order: 90
keywords: new, create, plan, preflight, receipt, authorize, apply, activate, workflow, operations, fixtures, examples, build
---

## What to do

Describe the result you want in plain words. You do not need tool names or internal ids. Check the plan, approve it when asked, then try one run.

## Steps for the assistant

Do not ask the person for internal ids or for the order of tools.

1. Call `assistant.context`, then look at installed operations (`operations.search`) and existing lines. Do not invent operation ids, installations or results, and do not claim shell access.
2. Operations labelled `development_example` are test fixtures, not real research, copywriting, browser checks or packaging. Never replace real work with a command that only prints success.
3. Check the executor's limits first. Do not invent image digests, exceed limits or use absolute artifact paths. Look at what each stage outputs and the next one reads.
4. Run `automation.preflight` on the **complete** request. If it is blocked, there is no receipt: explain what is missing and stop. Do not shrink the request to one stage.
5. Save with `automation.plan`, passing the `receipt_ref` (or `preflight_receipt`), never a raw definition. A receipt is used once.
6. Ask for approval (`automation.authorize`), then apply. A new line is created switched off; applying is not a successful run.
7. Activate, start and publish only with the person's approval and within their limits.

`max_repairs` in constraints is a note only; it does not build a correction loop. If something needed is missing, explain the setup step instead of proposing a pretend plan.

## Running it

`runs.start` answers at once with a `job_id`. Tell the person the id and read progress with `runs.get` when asked. If the reply was lost, check `runs.list` before starting again.

See also [adding software](help:adding-software).
