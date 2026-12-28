---
id: ai-providers
title: AI provider problems
summary: Daily call limit, account allowance, and which provider is tried next.
order: 40
keywords: ai, provider, providers, failed, quota, allowance, limit, cap, daily, codex, gemini, model, rate, 429, fallback
---

## What to do

1. Read the failure message. It tells you which of the two limits was reached.
2. **Lynewright's own daily call limit:** wait until the next day (the count resets at midnight UTC), or ask an admin to raise the limit.
3. **Your account allowance with the provider** (for example a subscription plan): wait until the provider resets it, or use another provider. Raising the Lynewright limit does not help here.
4. **Sign-in or key problem:** open **Settings, AI providers**, test the provider and sign in or replace the key there.
5. When it works again, retry the failed stage. See [a run failed](help:run-failed).

## "All AI providers failed"

Every provider that was switched on was tried and none answered. Check each one in **Settings, AI providers**. Adding a second provider gives Lynewright something to fall back to.

## The order

Providers are tried in the order you set. If one is unavailable, the next enabled one is used. A provider that is switched off is skipped.

## Why there are two limits

The daily limit protects your account from a line that loops or a busy day of testing. The provider's allowance is set by the provider and Lynewright cannot change it.

Test runs and rehearsals use the same limits as real runs. If you have a scheduled run later in the day, avoid many test runs before it.
