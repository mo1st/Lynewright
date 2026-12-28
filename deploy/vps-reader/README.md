# Isolated VPS reader

Three separate components let an assistant read a server without a shell: the `lw-vps-reader` socket service, a user log exporter with its spool, and the restricted MCP read interface. The reader has no root or sudo access, no supplementary groups, no Podman socket, no shell or subprocess path, no external network, and no production secrets. Its filesystem view contains only the read-only project mounts, the sanitized spool, the harmless fixtures and its own audit state.

These files are an example for one layout: an account named `lynewright` with rootless Podman, a production stack in `/home/lynewright/production/releases` (compose project `lynewright`) and a staging stack in `/home/lynewright/staging/current` (compose project `lynewright-staging`). Change the paths in the units, the service names in the policies, and the list of secret files in `InaccessiblePaths` to match your server before you install.

## Order of work and undo

| Step | Work | Undo |
| --- | --- | --- |
| 1 | List which folders and logs an assistant may read, and which files are secret. | Nothing changed. |
| 2 | Adapt the policy and the units, review `install.sh`, then run it as root. It creates only the dedicated reader, exporter, policy, spool, fixtures and units. | Run `uninstall.sh`. The audit database stays unless `--purge-audit` is supplied. |
| 3 | Check the installed reader with `tools/vps_reader_validate.py`. | Run `uninstall.sh`. No application container is changed. |
| 4 | Connect a staging MCP container to the socket. | Recreate that container without the socket mount and variable. |
| 5 | Connect the production MCP container while no run is active. | Unset `LYNEWRIGHT_VPS_READER_SOCKET` and recreate only that container. |

The install script does not edit or restart any application container, compose file or worker unit.

## Resource and retention limits

- Reader: `MemoryMax=256M`, `CPUQuota=50%`, `TasksMax=32` (this caps concurrent connection threads; `MaxConnections=` has no effect with `Accept=no`).
- Exporter: one run 5 minutes after the previous one ends, `MemoryHigh=384M`, `MemoryMax=512M`, `CPUQuota=50%`, `Nice=10`, `TimeoutStartSec=180`. Lower memory limits can stop the exporter; most of what it uses is reclaimable page cache.
- Spool: at most 20 MiB, one current snapshot per service, each log tail at most 500 lines and 500 characters per line. Reader freshness uses `LYNEWRIGHT_VPS_SPOOL_STALE_SECONDS` (integer 120–3600, default 900 seconds; invalid values use 900). Spool-backed success and stale responses include snapshot age and collector state; a collector run is failing if it is unfinished for more than 180 seconds or its last finish is older than the freshness threshold.
- Protocol: requests at most 16 KiB, responses at most 1 MiB, at most 30 requests per minute per peer PID and actor client ID, and at most 2 concurrent searches.
- Audit: hash-chained SQLite rows in `/var/lib/lw-vps-reader/audit.sqlite3`, retained for 30 days or 100,000 rows, whichever is smaller. Pruning starts a new verifiable suffix with an `audit.prune_checkpoint` row.

## Installation

`policy.template.json` may hold an `<YOU DECIDE>` marker for a choice that only you can make. `install.sh` refuses to proceed while one remains. The install script prints its planned actions and requires `INSTALL` twice: once before creating dedicated files, then once before enabling the socket and timer. If the second prompt is declined, use `uninstall.sh` to remove the prepared files.

The account's user-unit directory `/home/lynewright/.config/systemd/user` must already exist. The exporter spool directory uses mode `2750` (setgid plus `0750`) so files created by the account inherit group `lw-vps-reader` without adding the reader to another group. The units are installed with files mode `0644`; the reader's code copy is root-owned with directories `0755` and files `0644`.

Python's isolated `-I` mode ignores `PYTHONPATH`; the reader unit keeps the isolated interpreter and explicitly inserts only `/opt/lw-vps-reader/lib` before loading the module. The `PYTHONPATH` environment line is retained for clarity but is not relied upon.

The workers project contains only systemd user units, which do not have Docker Compose labels. Their service metadata is read from the spool, while environment label matching applies to the production and staging container projects. A missing or mismatched production/staging compose label blocks that project.
