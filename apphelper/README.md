# App helper

The app helper builds and runs apps for [Lynewright](../README.md): web apps, background programs and
command-line programs, in any language that has a recipe or a container file. It runs on Linux or in WSL
as an ordinary user, and every app is closed off with rootless [Podman](https://podman.io). The design is
in [docs/architecture/apps.md](../docs/architecture/apps.md).

## Set it up

You need Linux with systemd (or WSL with Ubuntu 24.04), Python 3.12 and Podman 4.9 or newer.

1. In the dashboard, open **Apps > Computers**, choose a name and copy the line.
2. Run the line in a terminal on that computer.

The setup checks the computer first. If something is missing, it says what and shows the command for it.
It writes the settings to `~/.config/lynewright/lynewright-app-helper.env` (only you can read it), proves
with small test containers that apps are really closed off, and starts a service for your user.

| To | Run |
| --- | --- |
| see its log | `journalctl --user -t lynewright-app-helper -f` |
| update it | the setup line without `--code`; the settings stay and running apps go on |
| change a setting | edit the settings file, then `systemctl --user restart lynewright-app-helper` |
| let apps run while you are signed out | `sudo loginctl enable-linger "$USER"` |
| remove it | `sh apphelper/setup.sh uninstall` (`--with-data` removes the data of the apps too, `--keep-apps` leaves the containers) |

`sh apphelper/setup.sh --help` shows every option. A second helper on the same computer needs its own
`--name`, `--set NAME_PREFIX=…`, `--set DATA_DIR=…` and `--set OPEN_PORT=…`.

The line downloads the helper from the main branch of Lynewright. For your own copy of Lynewright, or a computer
without access to GitHub, set another line on the server in `LYNEWRIGHT_APP_COMPUTER_COMMAND`. From a folder with
Lynewright it is:

```sh
sh apphelper/setup.sh --server {server} --code {code}
```

## What an app can and cannot do

- It runs as user 10001 without any rights, with a read-only file system and hard limits for memory,
  processor, processes and temporary space. It can write to `/tmp` and to its data folder, if it has one.
- Each app has its own closed network. It cannot reach the internet, this computer, your home network, the
  server or another app. When you approved hosts for it, a **gate** lets it reach exactly those, through
  `HTTP_PROXY` and `HTTPS_PROXY`. A program that ignores these variables reaches nothing. The gate refuses
  private and internal addresses, also when a listed name points to one.
- No port of the computer is opened for an app. Requests go through a private socket of its gate.
- Downloading packages and building are separate steps. Only the download has a network, and only to the
  hosts of the plan. Neither step sees your secrets.
- A new version replaces the old one only after its health check passed.

## Good to know

- **Apps with a data folder, and background programs,** are stopped before their new version starts, because
  two copies must not write the same files. If the new version fails, the old one is started again. The same
  happens when the memory is not enough for both. Other apps change without a break.
- **The data limit** is watched, not built in: rootless Podman cannot limit a volume on usual file systems.
  The helper measures every minute and stops an app that is over its limit. A single file can never be larger
  than the limit.
- **Secrets** are Podman secrets. They are not in the journal, the logs or the process list. Podman 4 does show
  the environment of a started container in `podman inspect` to the same user, so do not share this user.
- **Command programs** run in a fresh container for each job. Results are kept for 15 minutes. A job that was
  running while the helper itself was restarted is marked as failed, with that reason.
- **System packages** of a plan are installed in the image that runs, and also in the image that builds when both are
  the same kind of system (for example Debian). Compilers named there therefore stay in the finished image.
- **Container files** of a project may use base images from the admitted registries. The helper reads the file and
  writes a new one with one plain line for each instruction; only that one is built. Cache and `tmpfs` mounts are
  left out, `--link` too, and `ADD` of project files becomes `COPY`. Refused with a reason are: `ONBUILD`, text blocks
  with `<<`, all other mounts, `RUN --network` and `--security`, `ADD` with an address or an archive, variables in the
  options of `COPY`, and invisible signs.
- **The data folder of the helper** (`DATA_DIR`) belongs to it alone. It takes a new or empty folder and refuses one
  that holds other files.
- **When Podman does not answer in time,** nothing is removed or started again. Silence never means "gone".

## Opening apps in the browser

Apps open at `http://<app>.localhost:8090` on the computer itself. A private app needs the **Open** button of
the dashboard. Then a cookie, valid only for that app, keeps the browser signed in, for at most 8 hours
(`LYNEWRIGHT_APP_SESSION_SECONDS` on the server; one hour when an assistant made the link). Sign-ins end earlier,
with the next look at the list of wanted apps (`WANTED_SECONDS`), when the app is closed, when the setting who may
open it changes, or when the person was removed. While the server cannot be reached they go on until their end.

To open apps from other devices, put a web server with HTTPS and a wildcard name in front:

```
OPEN_BASE=apps.example.net   OPEN_SCHEME=https   OPEN_PUBLIC_PORT=443
```

It must pass the `Host` name on unchanged and send `*.apps.example.net` to `127.0.0.1:8090`. Set
`LYNEWRIGHT_APP_OPEN_SCHEME=https` on the server too.

**Use a domain for apps that has nothing else on it,** and above all not the dashboard: with the dashboard at
`lynewright.example.com`, take another domain such as `apps.example.net`, not `apps.example.com`. Programs under one
domain can set cookies for each other. With HTTPS the cookie of the helper has a name that browsers take only from
the very same address (`__Host-`), but the dashboard and other sites under that domain have no such protection.

## Settings

Every name begins with `LYNEWRIGHT_APP_HELPER_`. Lists have commas between their parts.

| Name | Usual value | Meaning |
| --- | --- | --- |
| `API_URL`, `TOKEN`, `ID` | from the setup | the server and the sign-in of this computer |
| `DATA_DIR` | `~/.local/share/lynewright/apps` | journal, sockets, builds and job files |
| `NAME_PREFIX` | `lwapp` | beginning of all names in Podman |
| `PODMAN` | `podman` | the program |
| `GATE_IMAGE` | `docker.io/library/python:3.12-slim` | a Python image for gates and small tools; downloaded when missing |
| `MAX_APPS` | 20 | apps that may run |
| `MAX_BUILDS` / `MAX_STARTS` | 2 / 4 | at the same time |
| `MAX_CALLS` / `MAX_JOBS` | 32 / 4 | requests and jobs of command programs at the same time |
| `MEMORY_MB` | 0 | memory for apps, builds and jobs together; 0 means three quarters of the computer |
| `CPU_MILLIS` | 0 | processor told to the server; 0 means all |
| `DISK_RESERVE_MB` | 2048 | disk space that always stays free |
| `BUILD_CPU_MILLIS` | 0 | processor of one build; 0 means shared out evenly |
| `BUILD_PIDS` / `BUILD_FILES` | 1024 / 500000 | processes in a build / files in a source |
| `GATE_MEMORY_MB` | 128 | limit of one gate (it uses about 10) |
| `SERVICE_MEMORY_MB` | 2048 | limit for the helper itself in its systemd service, without apps and builds; 0 means none. Run the setup again after a change |
| `LOG_MB` | 10 | log kept for each app |
| `SHARED_MEMORY_MB` | 64 | size of `/dev/shm` in apps, jobs and builds, for locks and queues between processes; it counts as memory of the app |
| `KEEP_VERSIONS` | 3 | old versions kept for going back; also `LYNEWRIGHT_APP_KEEP_VERSIONS` |
| `SYSTEM_LAYER_DAYS` | 7 | after this time system packages are installed afresh |
| `OPEN_PORT` | 8090 | port for the browser; 0 turns it off |
| `OPEN_BIND` | `127.0.0.1` | address it listens on |
| `OPEN_PER_ADDRESS` | 128 | connections that one address may have at the same time (one network with IPv6); 0 means no limit. This computer itself is not counted, because a web server in front stands for everybody. Set 0 when that web server is on another computer |
| `OPEN_BASE` | `localhost` | what comes after the name of the app |
| `OPEN_SCHEME` / `OPEN_PUBLIC_PORT` | `http` / 0 | what the browser sees when a web server is in front |
| `REGISTRIES` | Docker Hub, GitHub, Quay, Microsoft, AWS public | registries for base images; also `LYNEWRIGHT_APP_REGISTRIES` |
| `PACKAGE_HOSTS` | empty | more mirrors for system packages, besides those of the distribution |
| `PROXY_PORTS` | 80,443 | ports the gate allows |
| `BLOCKED_NETWORKS` | empty | more networks the gate refuses, such as `203.0.113.0/24` |
| `TEST_HOST` | `registry-1.docker.io` | host the self-test reaches to prove the list works |

Times in seconds:

| Name | Usual value | Meaning |
| --- | --- | --- |
| `WAIT_SECONDS` | 25 | how long one question for work waits at the server |
| `REPORT_SECONDS` / `PROGRESS_SECONDS` | 60 / 10 | how often running apps and builds report |
| `WANTED_SECONDS` | 120 | how often the list of wanted apps is compared |
| `CHECK_SECONDS` | 10 | how often containers are looked at (ends are noticed at once) |
| `DISK_CHECK_SECONDS` / `DATA_CHECK_SECONDS` | 3 / 60 | how often disk use of builds and data folders is measured |
| `CLEAN_SECONDS` | 900 | how often leftovers are removed |
| `STABLE_SECONDS` | 600 | after this time without a fault, restarts count from zero |
| `SETTLE_SECONDS` | 3 | a program without a health check must live this long |
| `STOP_SECONDS` | 10 | time to end properly |
| `PODMAN_SECONDS` / `PULL_SECONDS` | 60 / 1800 | patience with Podman / with downloading an image |
| `JOB_KEEP_SECONDS` | 900 | how long results of jobs are kept |
| `SELF_TEST_RETRY_SECONDS` | 300 | pause between self-tests while something is wrong |

## Test it

```sh
export PYTHONPATH="$PWD:$PWD/packages/execution-contracts"
python -m pytest apphelper/tests/test_units.py        # on every system
python -m pytest -s apphelper/tests/test_end_to_end.py   # real containers; Linux, about ten minutes
python -m apphelper check                             # only the self-test
python -m apphelper.tests.fake_server 8765            # a server in memory, to try the helper by hand
```
