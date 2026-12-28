# Linux deployment, backup and restore

Run the remote MCP server under systemd on a Linux server, and back up and restore a knowledge base together with its import task state. For MCP options, the health check and the logs, see [MCP host](06-mcp-host.md).

> The "部署演练" (deployment drill) workflow runs these steps on an Ubuntu VM (`tests/deploy/drill.sh`, real agentao against a fake model). Other distributions and real models are not tested in CI.

The two files used here are in the repo's [`deploy/`](https://github.com/jin-bo/guanlan/tree/main/deploy) directory. pip doesn't install them, so download them separately: `systemd/guanlan-mcp.service` and `guanlan-backup.sh`.

## Directories

| Path | Content | Back up? |
|---|---|---|
| `/opt/guanlan/venv` | Program | No, reinstallable |
| `/srv/guanlan/kb` | The KB: `raw/`, `wiki/`, `workspace/` (import task state), `.trash/`, `.agentao/` (sessions) | **Yes** |
| `/srv/guanlan/kb/.env` | Model key | Keep separately; not in the backup |
| `/etc/guanlan/mcp.env` | MCP token | Keep separately |
| `/var/lib/guanlan` | Home of the service user | See below |
| └ `.guanlan/jobs/` | Preimages used to roll back Web tasks | **Yes**, only this KB's part |
| └ `.guanlan/im/` | IM login credentials and state | Not by the script; if you use IM keep it separately, or log in again |
| └ `.guanlan/USER.md` | Asker profile | Not by the script; if you wrote one, copy it yourself |
| └ `.agentao/` | Skills, logs | No, skills reinstall themselves; back up skills you edited |

## Install

```bash
sudo useradd --system --create-home --home-dir /var/lib/guanlan --shell /usr/sbin/nologin guanlan
sudo install -d -o guanlan -g guanlan -m 750 /srv/guanlan

sudo python3 -m venv /opt/guanlan/venv          # Python 3.10+
sudo /opt/guanlan/venv/bin/pip install 'guanlan-wiki[mcp]'
```

Every later command runs as the `guanlan` user, so define a shorthand:

```bash
gl() { sudo -u guanlan env HOME=/var/lib/guanlan PATH=/opt/guanlan/venv/bin:/usr/bin:/bin guanlan "$@"; }

gl init /srv/guanlan/kb
sudo install -o guanlan -g guanlan -m 600 my-model.env /srv/guanlan/kb/.env   # model settings
```

**Always use the same user**: new pages are created with mode `0600`. If another user (root included) runs the import, the MCP server can't read those pages.

## Start the service

```bash
sudo install -d -m 755 /etc/guanlan
echo "GUANLAN_MCP_TOKEN=$(openssl rand -hex 32)" | sudo install -m 600 /dev/stdin /etc/guanlan/mcp.env
sudo install -m 644 guanlan-mcp.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now guanlan-mcp
curl http://127.0.0.1:8766/healthz     # ok
```

The service binds to loopback only. For access from other machines, put a reverse proxy in front to terminate TLS and add `--allowed-host <external domain>` to `ExecStart`.

To change options run `sudo systemctl edit guanlan-mcp`, write an empty `ExecStart=` line, then the new one:

- **Several KBs**: replace `-C /srv/guanlan/kb mcp` with `mcp --kb policies=/srv/guanlan/a --kb standards=/srv/guanlan/b`.
- **Q&A**: add `--allow-ask`. `ask` calls a paid model and has no overall time limit for a single KB, so set a timeout in the client.

The unit makes the KB **read-only** for the MCP server, so `ask` logs to `/var/lib/guanlan/.agentao/agentao.log`. That file holds full questions and answers.

## Import

An import can run for hours. Don't tie it to an SSH session; give it to systemd:

```bash
sudo systemd-run --unit=guanlan-import --uid=guanlan --gid=guanlan \
  --setenv=PATH=/opt/guanlan/venv/bin:/usr/bin:/bin --working-directory=/var/lib/guanlan \
  /opt/guanlan/venv/bin/guanlan -C /srv/guanlan/kb import /path/to/documents --yes

journalctl -u guanlan-import -f                      # progress
gl -C /srv/guanlan/kb import --status                # task state

# Pause: stop after the current document. Signal the main process only; `systemctl stop` aborts the current document.
# Only once ingesting has started: during parsing or splitting this abandons the whole task and you must import again
sudo kill -INT "$(systemctl show -p MainPID --value guanlan-import)"
```

To continue, use the same `systemd-run` with `import --resume` in place of `import …`. If the last run ended abnormally, run `sudo systemctl reset-failed guanlan-import` first, or the unit name is still taken.

The documents must be readable by the `guanlan` user. PDF and other formats also need a conversion backend, see [Convert](07-convert.md). The MCP server keeps serving during an import, and new pages are searchable right away.

## Routine checks

| What | Command |
|---|---|
| Service is available | `curl -f http://127.0.0.1:8766/healthz` (don't restart automatically on failure; read the log first) |
| Error log | `journalctl -u guanlan-mcp -p info -e`; for each `kind` see [MCP host](06-mcp-host.md#health-check-and-logs) |
| Why `ask` failed | `/var/lib/guanlan/.agentao/agentao.log` |
| Import task | `gl -C /srv/guanlan/kb import --status` |
| KB content | `gl -C /srv/guanlan/kb check` and `health` |

`detail=agentao_not_found` in the log means the unit's `PATH` lacks the virtualenv's `bin`.

## Back up

First stop the services that write to the KB. The MCP server can keep running:

```bash
sudo systemctl stop guanlan-web guanlan-im      # only if you run them
sudo ./guanlan-backup.sh backup /srv/guanlan/kb /var/backups/guanlan
sudo systemctl start guanlan-web guanlan-im
```

- **Why stop the Web host**: it also updates task records outside the write lock, so a backup taken while it runs may hold a KB and task state that don't match. The script refuses if it finds a Web or IM host running.
- The script holds the write lock during the backup. It refuses while an import is running; to back up now, pause the import first, see "Import". It also refuses while another KB on the same machine is importing. Don't start the Web host during a backup.
- Each backup is one directory with checksums. It appears under its final name only once it is complete.
- If `raw/`, `wiki/` or anything else is a symlink to outside the KB, the script refuses: the archive would hold the link but not its content.
- A backup contains conversations, logs and all documents. If the KB configures external MCP servers, it also contains the keys in `.agentao/mcp.json`. **Store it as sensitive data**, and copy it to another machine.
- If the services set `GUANLAN_JOBS_HOME`, pass `--jobs-home <same directory>` to both backup and restore.

Back up each KB separately. `guanlan zip` is for sharing; it has no task state and is not a backup.

## Restore

```bash
sudo systemctl stop guanlan-mcp guanlan-web guanlan-im      # stop every GuanLan service
sudo mv /srv/guanlan/kb /srv/guanlan/kb.old                 # if the old KB is still there; the script never overwrites
sudo ./guanlan-backup.sh restore /var/backups/guanlan/kb-20261228T100000
sudo install -o guanlan -g guanlan -m 600 my-model.env /srv/guanlan/kb/.env
```

When you restore on the same machine and have used Web background tasks, the old preimages are still there too. The script refuses and names the directory (`/var/lib/guanlan/.guanlan/jobs/<16-digit hex id>`); move it away as well and run the script again.

A backup can only be restored to its **original absolute path**: preimages are looked up by the KB's path, so under another path interrupted Web tasks can't be rolled back. On a new machine, create the user and directories first (see "Install"); if the user name differs, add `--owner <user>`.

Check before starting:

```bash
gl -C /srv/guanlan/kb check
gl -C /srv/guanlan/kb health
gl -C /srv/guanlan/kb import --status
```

Then start the MCP server and run a real query (`search`, then `read_page` on one result).

### Task state after a restore

| State at backup time | After the restore | What to do |
|---|---|---|
| Import: parsing or splitting | Failed | Import again |
| Import: awaiting confirmation | Unchanged | `import --resume --yes` |
| Import: ingesting | Paused | `import --resume`: finished documents are skipped, the interrupted one is redone |
| Web task: queued or waiting for the lock | Cancelled | Submit again if needed |
| Web task: running, preimage present | Interrupted | Choose roll back or keep in the task center |
| Web task: running, preimage missing | Interrupted, can't roll back | Inspect, then decide whether to retry |
| Web remove or restore task | Interrupted if it had started writing, otherwise cancelled | Preview and submit again |

- Nothing reruns by itself, so nothing is spent without you knowing.
- **Deal with interrupted Web tasks before importing**: a rollback also moves pages added after that task started into `.trash/`.
- If the Web host blocks writes because of a leftover process: after a reboot or on another machine the old process can't still exist, so confirm and release the block.
