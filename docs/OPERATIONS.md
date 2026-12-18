# Operating crew-dash

Everything here uses the installed `crewdash` command (`crewdash.cmd` on
Windows, with PowerShell-style options such as `-Json`). Install, ports, and
collection modes are in [INSTALL.md](INSTALL.md); what each service does is in
[ARCHITECTURE.md](ARCHITECTURE.md). Names below are for the default Compose
project, `crewdash`; with more than one install, pass `--data-home` and
`--project` on every command ([INSTALL.md](INSTALL.md#a-second-install-drills-and-tests)).

## Up, down, and status

```sh
crewdash up
crewdash down
crewdash status
crewdash status --json
```

- `up` runs `docker compose up -d --wait` with the rendered files in
  `<data home>/compose/` and waits until every service is healthy (exit 5 when
  one is not in time). The one-shot `migrate` service runs first, so the store
  schema and table TTLs are brought up to date on every start.
- `down` stops and removes the containers. Data stays in the data home and the
  named volumes. Containers removed by `down` do not come back when Docker
  restarts; run `up` again.
- `status` shows `docker compose ps`, then one line per long-running service:
  `collector`, `intake`, `clickhouse`, `ingest`, `sealer`, `detect`, `api`,
  `ui`. It exits 5 when any of them is missing, starting, or unhealthy.
  `--json` prints `{"project": "crewdash", "healthy": ..., "services": [...]}`.

The dashboard's **Health** page and the API's `/v1/health/pipeline` show the
same picture from inside: every health check, the end-to-end canary lag
against its target, validation failures, free disk (the `ingest` service's
`disk_free` reading, `warn` under 2 GiB), and the last audit seal. A canary,
ingest, or detect reading older than 600 s counts as `warn` with
`detail.stale_seconds`. The API also carries `collector_queue_size`, always
null: nothing writes it, and the page has no tile for it. `/v1/health` is
the API's own liveness check.

## Logs

```sh
crewdash logs
crewdash logs <service>
docker logs --follow crewdash-ingest-1
```

`crewdash logs` prints the Compose logs of every service, or of one (`collector`,
`intake`, `clickhouse`, `migrate`, `ingest`, `sealer`, `detect`, `api`, `ui`).
To follow one container, use `docker logs --follow` with the Compose container
name (`<project>-<service>-1`, so `crewdash-ingest-1` by default). Container logs use Docker's `json-file` driver,
rotated at 10 MB with 3 files kept per container.

More logs live in the data home:

- `spool/hooks/errors.jsonl`: the intake's own errors (for example a body it
  could not parse). `crewdash doctor` summarizes the last 24 hours.
- `logs/notify.last`: the event id `crewdash notify` resumes from.
- `logs/det06/`: the evidence the last `crewdash doctor` collected for its
  DET-06 self-check (see [doctor](#doctor)); each run replaces it.
- `spool/claims/<tag>.json`: the run each `crewdash claude` session declared
  (`--workflow`, or `crewdash run open` inside the session; see
  [declared runs](#declared-runs)).
- `spool/runs/<name>/runs/<slug>/<id>/events.jsonl`: the mirrored ledger of
  a project folder under no workspace root, kept up to date by the
  `crewdash run`, `runlog`, and `claude --workflow` commands.
- `spool/uploads/`: runs that client installs uploaded with a client token
  (`runs/<scope>/runs/<slug>/<id>/events.jsonl`, `claims/<tag>.json`), and
  `accepted.jsonl`, one line per accepted upload (token name, scope, offset,
  length, SHA-256; no content). Refused uploads are in
  `spool/hooks/errors.jsonl` with the kinds `upload_unauthorized`,
  `upload_invalid`, `upload_too_large`, `upload_closed`, `upload_no_run`, and
  `upload_forbidden` (a routine offset conflict is not recorded). See
  [client tokens](#client-tokens).

## Declared runs

`crewdash claude` gives every session a tag: `CREW_SESSION_TAG` in the
session's environment and `crew.session.tag` in its OpenTelemetry resource.
A run opened from inside that session is attributed to it as "declared",
ranked above the resource-attribute and folder rules. `crewdash claude
--workflow <slug>` declares the run itself when it starts the session (it
joins the workflow's open run in the current folder, or opens one). From the
project folder (the one that holds `runs/`), the agent, or you, can also
run:

```sh
crewdash run open <slug>
crewdash runlog event --run-dir runs/<slug>/<id> --step step-01 --event step_start --message "Step 1 - plan the work"
crewdash run close <slug> <id> --status complete
```

`run open` creates `runs/<slug>/<id>/` (the id defaults to `<UTC date>-N`),
appends `run_start` to `runs/<slug>/<id>/events.jsonl`, and, inside a
session, writes `<data home>/spool/claims/<tag>.json`, which ingest reads on
every refresh. `runlog event` appends one more ledger line (the event names
are those of `contracts/event.schema.json`; `--detail` is appended as given).
`run close` appends `run_end` with the status and closes the claim. None of
them touches Docker. Outside a session the ledger is still written and the
command says so; a run already open or closed, or a missing run folder, is
refused with exit 3. A project folder under no workspace root has its ledger
copied to `<data home>/spool/runs/<name>/` on every command, which ingest
reads like the other spools
([INSTALL.md](INSTALL.md#declared-runs-crewdash-run-open-and-crewdash-run-close)).
Neither a claim file nor a mirrored ledger is ever removed by the commands,
and nothing else prunes `spool/` either. A client install with a token
uploads the ledger and the claim to the stack instead of mirroring them
locally ([client tokens](#client-tokens)); uploaded runs appear under the
token's scope as their project.
On Windows, `crewdash.cmd claude -Workflow <slug>` is the same launcher; the
form that passes extra Claude Code arguments is in
[INSTALL.md](INSTALL.md#per-session-default-crewdash-claude).

## Client tokens

A client install that shares no folder with the stack uploads its runs to
the intake with a client token
([INSTALL.md](INSTALL.md#uploading-runs-with-a-client-token)). Manage the
tokens on the stack's host:

```sh
crewdash client-token new --name caio-box --scope caio_role_analysis
crewdash client-token list
crewdash client-token revoke --name caio-box
```

- `new` registers the token and writes it once to
  `<data home>/client-tokens/<name>.token` (0600). Hand that file to the
  client (`install --client <host> --token-file <file>`), then delete both
  copies; the stack keeps only its SHA-256 in `tokens/client_tokens.json`.
  The scope (default: the name) is the project the client's runs appear
  under; one active token per scope, and a name is never reused.
- `list` prints names, scopes, and dates, never tokens.
- `revoke` stops accepting the token at once (the intake reloads the
  registry when it changes) and deletes its hand-over file. Runs it uploaded
  stay. To rotate, revoke and make a token with a new name and the same
  scope.
- With no active token, the upload paths answer 404.
- On the client, `crewdash doctor` reports whether the stack accepts its
  token (`uploads`), and `crewdash sync` in a project folder uploads what a
  failed or offline command left behind.
- Uploaded runs are not sealed into the audit archive and, like the rest of
  `spool/`, are never pruned. Deleting `spool/uploads/runs/<scope>/` (and
  the claims naming that scope) stops ingest from reading them; what is
  already in the store stays until [retention](#retention) removes it.

## doctor

```sh
crewdash doctor
crewdash doctor --json
```

`doctor` runs in the one-shot `admin` container, which mounts the whole data
home and joins the backend network, so it can read every rendered file and
reach every service by name. In a client data home (`install --client`),
`doctor` and `status` run on the client instead and probe the stack's
endpoints from there; their checks are listed in
[INSTALL.md](INSTALL.md#a-client-only-install-no-docker). Each check is `ok`, `warn`, or `fail`; the command
exits 0 when nothing fails and 11 otherwise.

| Check | What it looks at |
|---|---|
| `settings` | `crewdash.yaml` and the environment load and validate |
| `layout` | every rendered file and folder exists (`crewdash.yaml`, `claude.env`, the Compose files, the plugin copy, `spool/hooks`, `spool/otlp`, `spool/uploads`, `tokens`, `watermarks`, `audit`, `keys`, `backups`) |
| `secrets` | each ClickHouse password file is present and well formed |
| `audit_key` | `keys/audit_ed25519.pem` exists |
| `plugin` | every HTTP hook in the plugin copy posts to `http://127.0.0.1:8503/v1/hooks`, and SessionStart has an async command hook |
| `claude_env` | `claude.env` turns telemetry on and sets every content-logging switch to `0` |
| `content_switches` | warns when any `content.*` switch in `crewdash.yaml` is on |
| `spool_writable` | `spool/hooks` is writable by the services' UID |
| `intake_errors` | warns when the intake recorded errors in the last 24 hours |
| `disk` | warns below 2 GiB free for the data home |
| `service_intake`, `service_api`, `service_ui`, `service_clickhouse`, `service_collector` | each service answers over the backend network |
| `host_curl` | warns when the host has no `curl` (the SessionStart hook needs it) |
| `det06_self_check` | DET-06: fails on a listener on a published port that is not on `127.0.0.1`, or an established or opening connection from an edge container (api, ui, intake, collector) to an address outside the private, loopback, and link-local ranges; warns when some evidence could not be collected |
| `det06_recorded` | when the services are probed, whether the self-check's `pipeline_health` reading (component `self_check`, check `det06`) was written |

Before it starts the `admin` container, `crewdash doctor` saves the DET-06
evidence under `<data home>/logs/det06/`: the host's listening TCP sockets
(`lsof` on macOS, `ss` on Linux and WSL, `Get-NetTCPConnection` on Windows) and
the TCP tables of the edge containers. The collector image has no shell, so its
table is read through a throwaway container that joins its network namespace.
`admin doctor` then reads that folder (`--det06-dir`) with the project's
published ports (`--published-ports`). Findings carry addresses and ports only.
The check runs whenever you run `doctor`; nothing schedules it.

A failing check names its fix; most say "re-run install", which is safe: install
keeps your `crewdash.yaml` edits, existing passwords, and the audit key.

## Backup

```sh
crewdash backup
```

A backup is a folder `<data home>/backups/<YYYYMMDDTHHMMSSZ>/` written by the
`admin` container over ClickHouse's HTTP interface:

- `manifest.json`: per table its `CREATE` statement, row count, file, size, and
  SHA-256;
- `tables/<table>.native.zst`: every row in ClickHouse's Native format,
  zstd-compressed;
- `audit/`: a copy of the audit archive.

It is written as `<name>.partial` and renamed when complete. Only the newest
`retention.backups_keep` backups (8 by default) are kept.

Scheduled backups run inside the stack: about once a minute the `sealer`
service runs whatever is due.

- **Weekly store backup**: a full backup as above (with its archive copy),
  once per ISO week (UTC).
- **Daily archive copy**: a standalone copy of the audit archive in
  `<data home>/backups/archive/<YYYYMMDDTHHMMSSZ>/` with its own manifest,
  once per UTC day; a weekly backup that succeeded in the same cycle covers it.

Each kind keeps its own newest `retention.backups_keep`. The last success and
attempt of each are kept in `backups/.backup_schedule.json`, so a restart
neither repeats nor skips a slot, and a failed run is retried an hour later.
Every run writes a `pipeline_health` reading (component `backup`, check
`weekly` or `archive_daily`), shown on the **Health** page. A failing backup
is logged and never stops the sealing.

Backups are also taken before `upgrade`, before `uninstall --purge`, and by
the teardown scripts, which run that purge
([INSTALL.md](INSTALL.md#removing-everything-the-teardown-scripts)). A purge
moves `backups/` aside to `<data home>.backups-<timestamp>` before it deletes
the data home; a teardown also puts the audit public key in that folder's
`keys/`. Copy backups off the machine if you need them to survive a lost disk;
they are plain files.

## Restore

```sh
crewdash restore
crewdash restore <backup>
```

Restore takes the newest backup unless you name one (`YYYYMMDDTHHMMSSZ`). It
checks every file's SHA-256 first, then makes the database equal to the backup:
it drops the rollup views and every table, recreates each table from its stored
statement, loads its rows, reinstalls the rollup views, and checks every row
count against the manifest. The audit archive is append-only and never
overwritten by a restore.

Restore is destructive for rows written after the backup. Take a fresh backup
first if you might want them back. After a restore, `crewdash backfill`
re-reads the file sources from the start and adds back what they still hold.

## Backfill

```sh
crewdash backfill
```

Backfill re-reads every ledger, run record, spool file, and transcript from
byte 0 with in-memory watermarks (the live service's watermarks never move)
and skips every `event_id` already stored, so a second backfill adds no rows.
It runs as a one-shot of the `ingest` service
(`docker compose run --rm --no-deps ingest`, task `admin backfill`), with that
service's workspace, transcripts, spool, and watermark mounts, because the
transcripts folder reaches the `ingest` container alone.

## Retention

| Tier | Contents | Kept |
|---|---|---|
| Hot | OTel exporter tables (`otel_*`), hook events, transcript metadata, pipeline health | `retention.hot_days`, 30 by default (90 if disk allows) |
| Rollups | `agg_hourly`, `sessions`, `agent_links` | `retention.rollup_hourly_days`, 400 by default |
| Indefinite | ledger events, run records, `runs_index`, `agg_daily`, `agg_tool_daily`, detections and their catalog | no TTL |
| Audit archive | hash-chained, signed daily segments | indefinite |
| Backups | weekly store backups and daily archive copies | the newest `retention.backups_keep` (8) of each |

To change retention, edit `retention` in `<data home>/crewdash.yaml`, then run
install again, which re-renders the collector's TTL into the Compose `.env` and
migrates:

```sh
crewdash install
```

The migration sets each table's TTL with `ALTER TABLE ... MODIFY TTL` when it
differs from the settings. Claude Code deletes its own transcripts after
`cleanupPeriodDays` (30 by default); see [INSTALL.md](INSTALL.md#collection-modes).

## Audit verify

```sh
crewdash audit verify
```

The `sealer` service seals every redacted spool line into a daily segment under
`<data home>/audit/YYYY/MM/`, chains each record to the one before it with
SHA-256 (across days), and signs each day's checkpoint with the Ed25519 key in
`<data home>/keys/`. `audit verify` checks, oldest day first, each checkpoint's
signature, each segment's SHA-256, every record's hash and link, and each
checkpoint's link to the previous day. It prints
`audit verified: <days> days, <records> records, <n> unsigned tail records`
and exits 0, or prints `FAIL` lines and exits 10.

Records appended after the open day's last checkpoint are an unsigned tail,
verified by the chain alone. Deleting the newest days cannot be detected
without an outside anchor, such as the archive copy in a backup or a public key
kept off the machine. The admin task behind the command also takes
`--audit-dir` and `--public-key`, so an archive copy can be checked against a
key you kept elsewhere. See [SECURITY.md](SECURITY.md#audit-hash-chain-and-signing-key).

After a teardown the data home is gone, but the folder it kept
(`<data home>.backups-<timestamp>`, here `<kept-dir>`) holds the public key
under `keys/` and the audit copies, once the archive had sealed days: one in
each store backup (`<YYYYMMDDTHHMMSSZ>/audit/`) and the daily copies
(`archive/<YYYYMMDDTHHMMSSZ>/audit/`). Check a copy offline with the app image,
mounting the folder read-only:

```sh
docker run --rm --network none --read-only --user "$(id -u):$(id -g)" \
  --volume <kept-dir>:/kept:ro crewdash:local admin audit-verify \
  --audit-dir /kept/<backup>/audit \
  --public-key /kept/keys/audit_ed25519.pub.pem
```

The teardown removes `crewdash:local` unless you pass `--keep-images`; after a
reinstall it exists again, or build it from the checkout with
`docker build --file docker/Dockerfile --tag crewdash:local .`. On Windows,
drop the `--user` option.

## Notifications

```sh
crewdash notify
```

`notify` follows the API's event stream (`/v1/stream?types=detection`) with
`curl`, resumes from the last event id after a reconnect, and raises a desktop
notification for each detection whose push decision is `push`: Notification
Center on macOS, `notify-send` on Linux when installed, a toast on Windows when
PowerShell can raise one, and a terminal line otherwise. Stop it with Ctrl-C.

## Upgrade and rollback

```sh
sh scripts/setup.sh upgrade
```

Run `upgrade` from an updated checkout (see [INSTALL.md](INSTALL.md#upgrade)).
The steps, as `contracts/cli.yaml` lists them: `admin backup`, tag the
rollback image, image, `admin render`, migrate, `up --wait`.

### Before the upgrade

`upgrade` refuses to start on a machine that is not installed (exit 8), and
then runs the same preflight as `install` before it changes anything: every
`--workspace` and the transcripts folder exist, Docker answers and runs Linux
containers on amd64 or arm64 with at least 4 GiB, Compose v2 is 2.24.0 or
later, and, with `--offline`, the pinned wheels are present. A failed
preflight exits 3 and names the fix. Preview the plan first:

```sh
sh scripts/setup.sh upgrade --dry-run
```

What to check yourself:

1. `crewdash status` is healthy and `crewdash doctor` finds nothing, so a
   problem after the upgrade is the upgrade's.
2. Free disk: the backup in step 1 writes every table into
   `<data home>/backups/`.
3. Running sessions: while the stack restarts, the plugin's hook posts fail
   as non-blocking errors and nothing receives OTel, so those minutes are
   lost. Upgrade between runs when you
   can.

### The sequence

1. preflight, then `admin backup` (if it fails, nothing changes);
2. tag the running app image as `crewdash:rollback` (`<project>:rollback`);
3. build the new `crewdash:local` (`<project>:local`, or pull `--image`),
   re-render, keep secrets;
4. migrate, then `up --wait`.

If step 3 or 4 fails, the script rolls back on its own: it re-tags
`crewdash:rollback` as the app image, re-renders with it, restores the backup
from step 1, and starts the previous stack. It then exits 6 (or 5 when the new
stack started but was not healthy) and names the step that failed.

If the rollback itself fails (exit 7), restore by hand from the backup taken in
step 1, the newest folder in `<data home>/backups/`:

```sh
crewdash restore <backup>
crewdash up
```

Migrations are forward-only, so a rollback always goes through a restore.

### After the upgrade

1. `crewdash status` lists every service as healthy.
2. The **Health** page reads `ok` within a minute: the canary, the ingest
   heartbeat, and the detect tiers write their first readings in that time,
   and the sealer records its idle row at most once a minute.
3. Runs and sessions re-derive on the ingest service's first reconcile,
   which at start covers every stored source row; a running run picks up
   its sessions without a manual step. The log says
   `re-deriving N run(s) and M session(s)`.
4. On an install made before 2026-10-17, drop ClickHouse's old system log
   tables by hand. The new server config keeps only `query_log` (3-day TTL)
   and removes the other system logs, but an existing table stays on disk
   until it is dropped (2.6 GB on 2026-10-17). List their sizes first, then
   drop the ones listed:

   ```sh
   docker exec -it crewdash-clickhouse-1 clickhouse-client
   ```

   ```sql
   SELECT table, formatReadableSize(sum(bytes_on_disk)) AS size
   FROM system.parts
   WHERE database = 'system' AND active
   GROUP BY table
   ORDER BY sum(bytes_on_disk) DESC;

   DROP TABLE IF EXISTS system.processors_profile_log;
   DROP TABLE IF EXISTS system.query_thread_log;
   DROP TABLE IF EXISTS system.trace_log;
   DROP TABLE IF EXISTS system.metric_log;
   DROP TABLE IF EXISTS system.asynchronous_metric_log;
   DROP TABLE IF EXISTS system.part_log;
   DROP TABLE IF EXISTS system.asynchronous_insert_log;
   DROP TABLE IF EXISTS system.background_schedule_pool_log;
   DROP TABLE IF EXISTS system.text_log;
   DROP TABLE IF EXISTS system.error_log;
   DROP TABLE IF EXISTS system.query_metric_log;
   ```

   `clickhouse-client` connects as the `default` user, which works only if
   that user has the grant. As shipped it does not: `default` is read-only
   with `SELECT ON system.one`, and `crewdash_writer` has its grants on
   `crewdash.*` only ([SECURITY.md](SECURITY.md#database-users-and-grants)),
   so the statements need a user with `DROP` on `system.*`. Until one is
   defined in `config/clickhouse/users.d/`, the tables stay; they stop
   growing once the new config is loaded.
