# Get started

From nothing to your first own line. You need no account, no cloud service and no AI key.

- [1. What you need](#1-what-you-need)
- [2. Install](#2-install)
- [3. Sign in](#3-sign-in)
- [4. Run a demo](#4-run-a-demo)
- [5. Make your first line](#5-make-your-first-line)
- [6. Go further](#6-go-further)
- [Install by hand](#install-by-hand)
- [Update, stop, back up, remove](#update-stop-back-up-remove)

## 1. What you need

- Linux, macOS, or Windows with [WSL](https://learn.microsoft.com/windows/wsl/install). On Windows, run every command inside the WSL window.
- [Git](https://git-scm.com/downloads).
- [Docker](https://docs.docker.com/get-started/get-docker/) with Compose, or Podman with Compose. Start it before you install.

## 2. Install

If you do not want to use a terminal, take the [file to double-click](../installers/README.md) for Windows. The file for the Mac needs one short line in Terminal. Both are new; when one stops, it says why, and the line below still works.

```sh
curl -fsSL https://raw.githubusercontent.com/mo1st/Lynewright/main/install.sh | sh
```

The first install builds the program, so it takes a while. At the end it prints the address, your sign-in email and a random password.

The password is shown once. It is also saved in the file `.env` in the folder `lynewright` in your home folder.

To choose your own email or another port, set them in front of `sh`:

```sh
curl -fsSL https://raw.githubusercontent.com/mo1st/Lynewright/main/install.sh | LYNEWRIGHT_ADMIN_EMAIL=you@example.com LYNEWRIGHT_PORT=8090 sh
```

## 3. Sign in

Open [http://127.0.0.1:8080](http://127.0.0.1:8080) and sign in. You can change the email and the password under **Account**.

Only your own computer can open this address. To reach it from other devices, see [Can I open it from my phone?](faq.md#can-i-open-it-from-my-phone-or-another-computer)

## 4. Run a demo

1. Open **Lines** and choose **Demo: check pages → keep the slow ones → review → notify**.
2. Press **Start run**, then **Start run** again. This line needs no values.
3. The run stops at **Your decision** and shows **Waiting**.
4. Open **Reviews**. You see three slow pages with a reason for each. Press **Approve** and confirm.
5. Open **Runs** and choose the run. It is **Done**, and every step shows what it did.

![The review page: three slow pages with a reason for each, and the buttons Approve and Reject.](assets/screens/review.png)

The other demos are explained in [Demos](demos.md).

## 5. Make your first line

This line asks a person about a task and then sends a message. It needs no other tool.

1. Open **Lines** and press **Create line**.
2. As **Line id** write `my-first-line`, and as **Name** write `My first line`. The id cannot be changed later.
3. Open **Advanced line definition** and replace the text with this:

```json
{
  "stages": [
    {
      "id": "ask",
      "label": "Ask before going on",
      "kind": "gate:review",
      "items_template": [
        {"id": "task", "label": "{{run.vars.task}}", "caption": "Is this ready?"}
      ]
    },
    {
      "id": "tell",
      "label": "Tell the result",
      "kind": "notify",
      "title": "My first line",
      "message_template": "Approved: {{run.vars.task}}"
    }
  ]
}
```

4. Press **Save line**, choose the line in the list, and press **Start run**. The box asks for `task`, because the line reads `{{run.vars.task}}`. Write something, for example `the new price list`.
5. Open **Reviews** and approve it. The run finishes.

What you just used:

| In the text | Meaning |
|---|---|
| `stages` | The steps, from first to last |
| `"kind": "gate:review"` | Stop and ask a person |
| `"kind": "notify"` | Send a message. It goes to the application log, and to Telegram when you connect it |
| `{{run.vars.task}}` | A value that is given at the start |
| `{{stages.ask.output...}}` | The result of an earlier step, by its `id` |

You can also build the steps with **Add a step** and forms, or ask a connected [AI assistant](assistants.md) to draft the line.

## 6. Go further

1. **Make an app.** Open **Start** and write what you want in one sentence, or open **Apps** and paste the address of a GitHub project. [Apps](apps.md) explains it.
2. **Connect a tool.** Open **Integrations** and enable one that comes with Lynewright, or [add your own](integrations-howto.md).
3. **Copy a bigger line** from [Example lines](examples.md) and change it.
4. **Control it by chatting** in the Gemini or ChatGPT app: [connect an assistant](assistants.md). No command line is needed.
5. **Get questions on your phone** with [Telegram](telegram.md).
6. **Start a line by itself** with an [automation rule](automation-rules.md), for example every morning.
7. **Learn every kind of step** in [Production lines](lines.md).

## Install by hand

Use this if you do not want to run the installer.

1. Clone the repository and open its folder.
2. Copy `.env.example` to `.env`. Set `LYNEWRIGHT_BOOTSTRAP_EMAIL`, a `LYNEWRIGHT_BOOTSTRAP_PASSWORD` of at least 12 characters, and a random `LYNEWRIGHT_SECRET_KEY` of at least 32 characters. `openssl rand -hex 32` makes one.
3. Run `docker compose up --build -d`. It refuses to start without the password and the key.
4. Open [http://localhost:8080](http://localhost:8080) and sign in.

Keep `.env` private. Never put it in a repository.

## Update, stop, back up, remove

Run these in the install folder (`~/lynewright` if you did not choose another). With Podman, write `podman compose` in place of `docker compose`.

| To | Run |
|---|---|
| update | `sh install.sh` |
| stop | `docker compose stop` |
| start again | `docker compose up -d` |
| see what the program writes | `docker compose logs --tail 100 api` |
| remove everything | `sh uninstall.sh`. It asks first, and then deletes your lines, runs and files too |

**Back up** two things: the file `.env`, and the Docker volume whose name ends in `lynewright-data`. The volume has your lines, runs and files. The key in `.env` opens the stored passwords, so a copy of the volume without `.env` is not enough. Stop Lynewright before you copy the volume.

Something does not work? See [Questions and problems](faq.md).
