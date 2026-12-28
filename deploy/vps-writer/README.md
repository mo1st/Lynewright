# Managed mode: edit files and restart services through MCP

This folder installs the write side of the server tools. The plain guide for users is
[docs/vps-control.md](../../docs/vps-control.md). This page is for the person who installs and reviews it.

Nothing here runs on its own. Without `LYNEWRIGHT_VPS_MODE=managed` and `LYNEWRIGHT_VPS_WRITER_SOCKET`, the MCP server
offers exactly the read tools it offered before. The reader in `deploy/vps-reader` is not changed.

## Parts

| Unit | Runs as | Can | Cannot |
| --- | --- | --- | --- |
| `lw-vps-writer` | the account that owns the project files | write in the folders named in the policy, keep backups and the audit log | start any program, use the network, reach Podman, Docker or D-Bus |
| `lw-vps-sandbox@` | a new throw-away account for each run | run the tests and health checks of the policy on a private copy | reach a network, the real files, or the other sockets |
| `lw-vps-actions@` | the account that owns the services | run the restart or image command of one approved action | see project files, use the network itself, accept a command from its caller |

Why three units and not two: a test runs code that the assistant has just written and nobody has approved. It must not
run in the process that can write the real files, or in the one that can restart services.

The action unit receives the approved content and an approval, never a command to trust. It builds every command again
from its own copy of the policy, compares the result with the approved content, checks the approval again, and remembers
the action id so that it runs once.

## Install

Requirements: systemd 250 or newer, Python 3.10 or newer at `/usr/bin/python3`, and root. For services of a normal user:
`loginctl enable-linger <user>`. For containers: rootless Podman with that user's `podman.socket` enabled.

1. Copy `settings.example.json` to `settings.json` and `policy.template.json` to `policy.json`, and edit both.
   `policy.example.json` shows every field.
   - `writer_user` owns the project files. `service_user` owns the services. They may be the same account.
   - `mcp_uid` is the **host** user id of the MCP process. Find it with `ps -eo uid,args | grep mcp_server`. In rootless
     Podman it can be a mapped id. It must not be root: give the `mcp` service a `user:` in your compose file first.
   - `project_folders` gives the real folder of each project. In the policy its `root` is always `/srv/lw-rw/<project>`.
2. Look at the result without changing anything:
   `python3 render.py --settings settings.json --policy policy.json --out /tmp/lw-vps-writer-preview`
3. Run `sudo ./install.sh settings.json policy.json`. It prints the plan and the policy, and asks you to type `INSTALL`
   twice: before it creates files, and before it starts the sockets.
4. Apply `compose.vps-writer.override.yml` to the `mcp` service and recreate only that service.

To change the policy or the settings later, run `uninstall.sh` and then `install.sh` again. The audit log and the backups
stay. Running patches and actions must have ended first.

To remove everything: `sudo ./uninstall.sh`, or `sudo ./uninstall.sh --purge-state` to delete the audit log and the
backups too. Then remove the compose override.

## Policy

All fields of the reader's policy still apply. These are new:

| Field | Meaning |
| --- | --- |
| `writable_paths` | Globs that may be written. `*` stays in one folder, `**` crosses folders. A writable project must list at least one. |
| `test_commands` | Lists of arguments. At least one is needed before a change can be promoted. |
| `health_check` | One list of arguments. It runs on a fresh copy after a change. If it fails or cannot start, the old files are put back. |
| `data_dirs` | Folders that are left out of the test copy, for example uploads. |
| `managed_services` | Services that may be restarted. |
| `restart_argv` | For a container: `["podman", "restart", "<name>"]`. Without it, `systemctl --user restart <name>` is used. |
| `recreate_argv` | Template for an image update, with one `{image}`. Only `podman run` and `podman compose up` are accepted. |
| `approval` | `"human"` (default) or `"none"`. `"none"` is refused for production, and for a project that shares files or services with one that needs approval. |

Deny rules always win over `writable_paths`. Built in: `.env` files, keys, tokens, databases, sockets, `.git`, systemd and
Quadlet units, shell start files, system folders, and everything that belongs to the reader or the writer. A policy whose
writable project overlaps one of these locations stops the writer from starting.

Do not list files that run on the host as the service account, such as a compose file or a script started by a unit, unless
you accept that a promoted change can then run any code as that account.

## Signed approvals (recommended for production)

By default the writer trusts the MCP process when it says that a person approved. With `"signed_approvals": true`:

- `install.sh` creates a random key. The writer and the action unit read it, and so does the `api` service through
  `compose.signed-approvals.override.yml`. The `mcp` service must never get it.
- The `api` service receives the Telegram tap and signs it: action, content hash, decision, person and time.
- The writer and the action unit refuse an approval without a valid signature. Approval prompts inside an MCP client can
  then not be used for these tools; every request goes to the linked Telegram reviewer.

## Threat model

Protected against:

- An assistant that is wrong or was tricked by text it read. It can prepare and test, but a person sees the exact
  difference, hashes and commands before anything real changes.
- Commands in a request. There is no field for one, and a request that contains one is refused.
- Paths that leave the project: `..`, absolute paths, symbolic and hard links, and links that are swapped in while a file
  is being written. Files are opened relative to folder handles that do not follow links.
- Approvals that are old (15 minutes), used before, meant for something else, or given for content that has changed since.
- Another local account: the socket accepts one user id.
- A crash in the middle of a change. At the next start the old files are put back; if that is not possible, the patch is
  marked `needs_attention`.

Remaining risks:

- **Without signed approvals**, a taken-over MCP process can invent an approval and write inside `writable_paths` or
  restart the listed services. It still cannot leave those folders or choose a command.
- **With signed approvals**, a taken-over MCP process can still send the reviewer a misleading message, or change the
  pending request in the shared database before the tap. If Telegram uses a webhook, protect its secret: whoever can post
  to it can imitate a tap.
- Anyone who already is `writer_user`, `service_user`, root or the MCP user id does not need this service, and
  `writer_user` can edit the writer's audit database. The newest hash of the audit chain is therefore also written to the
  system journal after every request, which only root can change.
- Tests are evidence, not a boundary. Code under test can print "passed", and test output can show any project file that
  is not denied.
- `"approval": "none"` means that an assistant can change those files and restart those services with nobody asked.
- The action unit holds the user's D-Bus and Podman sockets, which can do anything that account can do. Its narrowness
  comes from its small code, not from the kernel.
- Between the last hash check and the rename of a file there are a few microseconds in which an edit by someone else
  would be lost. The backup holds the older version.
- Access control lists and extended attributes of a replaced file are not kept. Owner, group and mode are.
- An image update pulls an image that the policy does not know in advance. The person approves its digest.
- All clients with `vps:read` can see all patches of all projects in the policy.

## Limits

20 files and 512 KiB per file in one patch, 24 hours to promote it, 100 open patches, one hour to use a prepared service
action, 60 requests per minute, 2 MiB per request, one file change and one service action at a time. An approval text
longer than 24,000 characters (3,900 on Telegram) is refused, never shortened. Backups of promoted changes are kept in
`/var/lib/lw-vps-writer/backups` until you delete them.
