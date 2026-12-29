# Combine projects

Most of what you need already exists on GitHub. One project searches the web, another checks websites, a third makes pictures. Each does its own part well, and none of them reaches your goal alone.

Lynewright helps you **find** such projects, **connect** them, and **join** them in one line that works towards the goal. You do not write the parts again, and the projects do not have to know each other.

![One goal, several projects: market search, website check, texts, pictures, your approval and the launch of the ads in one line. A second line reads the results every day, finds weak ads and asks before it stops them.](assets/combine-projects.svg)

- [Ask for a goal, not for a tool](#ask-for-a-goal-not-for-a-tool)
- [What happens then](#what-happens-then)
- [How much work is a connection](#how-much-work-is-a-connection)
- [Goals and projects that fit](#goals-and-projects-that-fit)
- [Before you use a project](#before-you-use-a-project)

## Ask for a goal, not for a tool

[Connect an assistant](assistants.md), for example Gemini, ChatGPT or Claude. Then say what you want to reach:

> **You:** I want to launch my new product. Study the market, check my website, prepare the ads, launch the ones I approve, and watch them. Look on GitHub for projects that can do each part.
>
> **You:** Which of these is active, has a free licence and a web API?
>
> **You:** Use the first two. For the pictures I already have ComfyUI.
>
> **You:** Now join them in one line, and ask me before anything costs money.

Without an assistant you can do the same by hand: choose the projects yourself, and give their links to **Integrations → Add integration**.

## What happens then

1. **Search.** The assistant looks at the tools that you already have. For what is missing it searches public repositories on GitHub and sees their stars, licence, language and last change.
2. **Look inside.** It inspects a promising repository at a fixed version and keeps a draft of the connection. Nothing is installed or started.
3. **Connect.** The operations of the project become tools. You approve the connection, and you choose which operations may be used.
4. **Try.** One harmless call shows that the connection works. Only then can it be switched on.
5. **Join.** The tools become steps of one line. The result of one project is the input of the next, also files. Between them you can put your own rules, an AI model, or a person who approves.

## How much work is a connection

That depends on what the project offers.

| The project has | What you do |
|---|---|
| a web API with an [OpenAPI](integrations/openapi.md) description | run the project, import the description |
| an [MCP server](integrations/mcp.md) that runs | give its address |
| an MCP server for Node.js, as a single npm package | nothing by hand: Lynewright can [build and host it](architecture/managed-source-workers.md) after your approval, when an administrator has set up a worker |
| a web API with only written documentation | [paste the documentation](integrations/add-from-link-or-docs.md), check the draft |
| only a command line | put a [small wrapper](integrations/cli-wrapper.md) around it |
| Python code | write a [small class](integrations/native.md) |

So Lynewright does not install every repository by itself. Apart from the npm packages above, you run the project where you like, and Lynewright uses it.

## Goals and projects that fit

These are ideas, not a fixed list. The projects are independent and do not come with Lynewright, and we have not tested each of them with it. All of them offer a web API or a command line, so they can be connected in one of the ways above.

| Goal | One line |
|---|---|
| **Launch a product and advertise it** | [SearXNG](https://github.com/searxng/searxng) studies the market → [Lighthouse](https://github.com/GoogleChrome/lighthouse) checks your website → your AI model writes the texts → [ComfyUI](https://github.com/Comfy-Org/ComfyUI) makes the pictures → **you approve** → the API of your ad platform starts the ads. A second line reads the results every day, with [Matomo](https://github.com/matomo-org/matomo) for the visits, and asks before it stops a weak ad |
| **Watch competitors and act** | [changedetection.io](https://github.com/dgtlmoon/changedetection.io) sees a new price → [Crawl4AI](https://github.com/unclecode/crawl4ai) reads the page → your AI model compares it with your offer → **you decide** → [listmonk](https://github.com/knadh/listmonk) sends the newsletter, and your posts go out over your social accounts |
| **Answer customers in their language** | [Chatwoot](https://github.com/chatwoot/chatwoot) brings the message → [LibreTranslate](https://github.com/LibreTranslate/LibreTranslate) translates it → your AI model drafts an answer → **you approve** → the answer goes back in the language of the customer |
| **From a pile of paper to clean books** | [Paperless-ngx](https://github.com/paperless-ngx/paperless-ngx) keeps the scans → [Docling](https://github.com/docling-project/docling-serve) reads the tables → rules check the sums → **you approve each one** → [Firefly III](https://github.com/firefly-iii/firefly-iii) records it |
| **Keep your software safe** | [Gitea](https://github.com/go-gitea/gitea) lists your projects → [Trivy](https://github.com/aquasecurity/trivy) and [OSV-Scanner](https://github.com/google/osv-scanner) look for known holes → only the serious ones stay → your AI model explains them → **you choose** → a task opens in Gitea |
| **One recording, many languages** | [FFmpeg](https://github.com/FFmpeg/FFmpeg) takes the sound → [Whisper](https://github.com/openai/whisper) writes it down → LibreTranslate translates it → [Piper](https://github.com/OHF-Voice/piper1-gpl) speaks it → **you listen and approve** → FFmpeg puts it together |

Two complete lines for the first goal are ready to copy: [launch a product](examples.md#launch-a-product-with-several-projects) and [watch the ads](examples.md#watch-the-ads-and-stop-the-weak-ones).

**Parts can be used again.** LibreTranslate is in two of these lines. Connect it once, and every line of the project can use it. To replace a part, change one step; the others stay as they are.

## Before you use a project

- **Read its licence.** A search result shows the licence that GitHub found. It does not check it for you.
- **Look at who keeps it alive.** The last change and the open problems say more than the stars.
- **Give it little.** Approve only the operations that you need, and only the secrets that it needs. [Integration security](integrations/security.md) says what is kept apart and what is not.
- **Ask a person before money or publishing.** Put a review step before every step that cannot be undone.

[Known limits](integrations/known-limits.md) says what is missing today.
