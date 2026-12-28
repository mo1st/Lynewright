---
id: approvals
title: Approvals and taps that did nothing
summary: Telegram and assistant prompts, how long you have, and what to do when a tap seems lost.
order: 20
keywords: approve, approval, reject, tap, button, telegram, prompt, expired, timeout, declined, decline, desktop, elicitation, review, nothing happened
---

## If your tap did nothing

1. Ask your assistant to check the request with `approvals.list` or `approvals.get`. It shows whether it is waiting, answered, used or expired.
2. If it is **approved but not used yet**, ask the assistant to run the same action again. That is when the approval is applied.
3. If it is **expired or already used**, ask for a new request and tap the new message.

## How long you have

- **Time to answer:** 30 minutes by default, counted from when the question is sent.
- **Time to use the answer:** 60 minutes by default, counted from your tap.

An admin can change both in **Settings, Limits**. One tap is used once. A second action needs a second approval.

An admin can also answer in the dashboard, under **Reviews**, unless the question may only be answered in Telegram.

## If the assistant says you declined, but you saw nothing

Some desktop AI apps refuse their own approval prompts without showing them. Lynewright notices a refusal within the first few seconds and asks you in Telegram instead. If it still happens, choose **In Telegram** below.

An admin can set where questions are asked:

- **Automatic:** in the assistant app when it can show questions, otherwise in Telegram.
- **In the assistant's app.**
- **In Telegram:** in your linked chat.
- **Only in Telegram:** nothing but your tap counts, and no assistant can choose another way. This is the safest choice.

Plan approvals, switching a rule on, installing, testing and enabling software, and review decisions all ask a person. An assistant's own proposal is never your decision.

For Telegram, connect the bot and link yourself as reviewer under **Settings, Telegram**, in the same project.

## Why it is strict

An approval is tied to one exact item, one version of it and one assistant connection. If the line or the content changes, or a different connection asks, the old tap does not count. This stops anyone, including the assistant, from using your "yes" for something you did not see.
