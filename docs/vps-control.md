# Fix files and restart services on your server from an assistant

Lynewright can let an AI assistant look at your server, repair a file and restart a service, without giving it SSH or a
command line. You decide in one file on the server what it may touch, and a person approves each change.

This is off by default.

## What an assistant can and cannot do

| Mode | It can | It cannot |
| --- | --- | --- |
| Off (default) | nothing on the server | |
| `readonly` | list and read allowed project files, read cleaned logs and service states | change anything |
| `managed` | also prepare a file change, test it on a copy, and, after a person approves, write it, undo it, or restart a listed service | run a command of its own, open a shell, leave the listed folders, change secrets or system files |

In every mode:

- `.env` files, keys, databases, `.git`, systemd units and Lynewright's own server files can never be written.
- Tests, health checks and restart commands come only from the policy file, which belongs to root. The assistant can
  choose *which* listed service, never *what* runs.
- Everything is recorded in a log whose entries are chained, so a later edit of the log can be noticed.

## Turn it on

You need root on the server, systemd, and about 15 minutes.

1. Set up the reader first (`deploy/vps-reader`). The assistant needs it to read files and logs.
2. In `deploy/vps-writer`, copy `settings.example.json` to `settings.json` and `policy.template.json` to `policy.json`.
   Fill in your account, your project folder, the folders that may be written, a test command and your services.
   Use the same project names as in the reader's policy. The [README](../deploy/vps-writer/README.md) explains every field.
3. Run `sudo ./install.sh settings.json policy.json`. Read the plan, then type `INSTALL`.
4. Add `compose.vps-writer.override.yml` to the MCP service and recreate that service. It sets:

   ```
   LYNEWRIGHT_VPS_MODE=managed
   LYNEWRIGHT_VPS_WRITER_SOCKET=/run/lw-vps-writer/writer.sock
   ```

5. In **Settings → Assistants**, give your assistant's connection the permissions `vps:read`, `vps:write` (files) and
   `vps:service` (restarts). Give only what you need.

Start with a test project. Mark it `"environment": "staging"` and try the example below on it.

### Who approves

Approval requests appear in the assistant's own app when it supports them, or in the linked
[Telegram](telegram.md) chat. Some desktop apps decline such prompts without showing them. Such a refusal does not count, and
the question goes to Telegram.

You have 30 minutes to answer (you can change this in Settings). After your tap, the approval is valid for 15 minutes, for one
action, and only for the exact content that was shown. If the file changes in the meantime, you are asked again.

For a server that matters, turn on **signed approvals** in `settings.json`. Then only a real tap in Telegram counts, and a
hacked MCP service cannot invent one. Requests inside the assistant's app no longer work for these tools in that setup.

You can switch approval off for a project, but only in the policy file, and only if its environment is `staging` or
`test`. It is not possible for production, and no assistant can change it.

## Example: repair a file and restart the service

You write: *"The shop is down. Find out why and fix it."*

1. The assistant reads the log with `vps.logs.tail` and finds `site.json: Expecting ',' at line 14`.
2. It reads the file with `vps.files.read`, which also gives the file's fingerprint (`sha256`).
3. It calls `vps.patch.prepare` with that fingerprint and the correction:

   ```json
   {"project": "shop", "changes": [{
     "path": "config/site.json",
     "expected_sha256": "9f2c…",
     "edits": [{"old_text": "\"port\": 8080\n", "new_text": "\"port\": 8080,\n"}]
   }]}
   ```

   Nothing has changed on the server yet.
4. `vps.patch.test` runs your test command on a private copy, without network access.
5. `vps.patch.promote` asks you. You see the project, the file, both fingerprints, the difference and the test result:

   ```
   Change these files on the server?

   Server project: shop (production)
   Files:
   - modify: config/site.json
       before 9f2c…
       after  41d7…
   Difference:
   | -    "port": 8080
   | +    "port": 8080,
   Tests passed on a copy, without network access:
   ["/usr/bin/python3", "-m", "json.tool", "config/site.json"] exit code 0
   ```

   You approve. The file is replaced, a backup is kept, and your health check runs. If the health check fails, the old
   file comes back by itself.
6. `vps.service.prepare_action` prepares the restart. `vps.service.apply_approved_action` asks you again and shows the
   exact command. After your approval it restarts the service and checks that it runs. If it does not, it tries once more
   and then reports the failure.

A second approval for the restart is intended: one approval never covers two actions.

## Undo a change

Ask: *"Roll back the last change in shop."* The assistant finds it with `vps.patch.list` and calls `vps.patch.rollback`.
You see what will be put back and approve it. Then restart the service again if it reads the file only at its start.

A rollback is refused if someone has edited the file after the change, so that their work is not lost.

`needs_attention` in the state of a patch means that Lynewright could not put every file back, usually because someone
edited one at the same time. Compare the files with `vps.patch.get`, then roll back again or correct the file yourself.

If MCP itself does not work, the backups are on the server in `/var/lib/lw-vps-writer`. Keep SSH access for that case.

## Turn it off

- **Quickly:** `sudo systemctl stop lw-vps-writer.socket lw-vps-writer.service`. Every write is refused from then on.
- **Back to read-only:** remove the compose override, or set `LYNEWRIGHT_VPS_MODE=readonly`, and recreate the MCP service.
- **Completely:** also run `sudo deploy/vps-writer/uninstall.sh`. The log and the backups stay unless you add
  `--purge-state`.
- **For one assistant:** remove its `vps:write` and `vps:service` permissions, or delete the connection, in Settings.

## When something is refused

| Answer | Meaning |
| --- | --- |
| `not_writable` | The path is not in `writable_paths` of that project. |
| `denied_name`, `denied_path` | The file is protected in every setup, or by your deny rules. |
| state `stale` | The file has changed since the patch was prepared. Read it again and prepare a new patch. |
| `approval_required` | Nobody has approved this yet. |
| `approval_expired`, `approval_content_changed`, `approval_already_used` | The approval does not fit any more. Ask again. |
| `signed_approval_required` | Signed approvals are on, and this one did not come from a Telegram tap. |
| `busy` | Another change is running. Look at its state and wait. |
| `writer_unavailable` | The writer does not run, or the MCP process uses another user id than `mcp_uid`. |

## What this does not protect against

A person who approves without reading. Code that you made writable and that your server then runs. An attacker who already
has root or your own account. The full list is in the
[threat model](../deploy/vps-writer/README.md#threat-model).
