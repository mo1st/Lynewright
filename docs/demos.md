# Demos

Four demo lines come with Lynewright. They need no key and no other service, they call nothing on the internet, and they publish nothing. The data is invented.

They are there when `LYNEWRIGHT_DEMO=1` is set, which is the default. [Get started](getting-started.md) shows how to install.

![Short film of a demo: a line checks web pages, keeps the slow ones, waits for a person, and finishes after the approval.](assets/screens/demo.gif)

| Demo | Shows | Start values |
|---|---|---|
| [Check pages](#check-pages) | filter and sort data, then ask a person | none |
| [Write a note](#write-a-note) | a start value, a review, and a result made after it | `topic` |
| [A list with one failure](#a-list-with-one-failure) | one step for every item, and retry only what failed | none |
| [A picture](#a-picture) | review a file, and hand it to the next tool | none |

## Check pages

**Demo: check pages → keep the slow ones → review → notify**

1. **Check the pages** returns five pages with their loading time.
2. **Keep the slow ones** keeps the pages above three seconds, slowest first. This is a `map` step: no code.
3. **Your decision** stops and shows you the three that are left.
4. **Tell the result** sends a message with the slowest page.

![The review page: three slow pages with a reason for each, and the buttons Approve and Reject.](assets/screens/review.png)

Try this: press **Edit** on the line, open **Advanced line definition**, change `"value": 3` to `"value": 5`, save, and start it again. Now only one page is left.

![The finished run: every step is done and shows what happened.](assets/screens/run-done.png)

## Write a note

**Demo: write → review → format → notify**

The line needs a `topic`, so the start box asks for it. A small built-in writer makes a note (it is not an AI). After you approve, the next step formats it.

![The start box asks for the value topic, because the line cannot run without it.](assets/screens/start-run.png)

Try this: press **Reject** and give a reason. The run ends as **Rejected**, and the format step never starts.

## A list with one failure

**Demo: list → for each → review → notify**

One step runs for each of three items, and the second fails on purpose the first time. The run goes on with the other two and ends as **Partly done**.

Open the run, choose **Items**, and press **Retry failed items**. Only the failed one runs again, this time it works, and the run becomes **Done**. The planned failure happens once after each start of the server.

![A run with one failed item out of three, and the button Retry failed items.](assets/screens/items.png)

## A picture

**Demo: image → review → inspect link → inspect upload → notify**

This one is in its own project. Choose **Lynewright media demo** in the **Project** box at the top left, then open **Lines**.

The line makes a small picture and shows it for review. After you approve, it hands the file to the next tool in two ways: as a link and as an upload.

## More pictures

| | |
|---|---|
| ![The overview page: what waits for you, across all projects.](assets/screens/overview.png) | ![The integrations page: a searchable list of tools with their status.](assets/screens/integrations.png) |
| **Overview** | **Integrations** |

<p align="center"><img src="assets/screens/phone-dark.png" width="300" alt="A review on a phone in the dark theme."></p>
<p align="center"><strong>A review on a phone, in the dark theme</strong></p>

## Remove the demos

Set `LYNEWRIGHT_DEMO=0` in `.env` and run `docker compose up -d`. From then on no demo line is added at the start. To remove those that are already there, open each line, choose **More**, and remove it.

## Next

[Example lines](examples.md) has complete lines for real work, and [Get started](getting-started.md#5-make-your-first-line) shows how to make your own.

The pictures and the film on this page are made from the real dashboard by `frontend/scripts/capture-demo.mjs`.
