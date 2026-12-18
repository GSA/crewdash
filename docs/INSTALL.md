# Installing crew-dash

crew-dash runs entirely as Linux containers in Docker Compose on your own
machine. The host keeps only two things: the setup script, which installs itself
into the data home as the `crewdash` command, and the hook plugin's
configuration, which Claude Code reads. Every port is published on `127.0.0.1`
only. Nothing else is installed on the host, and no host interpreter (Python,
`uv`, Node) is needed.

Contents: [prerequisites](#prerequisites), [install](#install),
[the crewdash command](#the-crewdash-command), [ports](#ports),
[reaching crew-dash from another container](#reaching-crew-dash-from-another-container),
[a client-only install](#a-client-only-install-no-docker),
[a second install](#a-second-install-drills-and-tests),
[collection modes](#collection-modes),
[tracking a workflow run](#tracking-a-workflow-run-step-by-step),
[installing the plugin](#installing-the-hook-plugin),
[starting on login](#starting-on-login), [upgrade](#upgrade),
[uninstall](#uninstall) and
[removing everything](#removing-everything-the-teardown-scripts),
[verifying an install](#verifying-an-install),
[troubleshooting](#troubleshooting-by-preflight-message), and
[organization policies that stop collection](#organization-policies-that-stop-collection).

Day-to-day operation (backups, restore, logs, `doctor`) is in
[OPERATIONS.md](OPERATIONS.md).

## Prerequisites

Every platform needs the same one thing: **Docker with Compose v2**, running
Linux containers, on amd64 or arm64. Preflight checks it through Docker itself:

| Check | Requirement | Where it comes from |
|---|---|---|
| Docker reachable | `docker info` answers for your user | setup script |
| Container OS | `linux` (not Windows containers) | `docker info` |
| Architecture | amd64 (`x86_64`) or arm64 (`aarch64`) | `docker info` |
| Memory | Docker reports at least 4 GiB (`CREWDASH_MIN_MEMORY_BYTES` sets another floor, in bytes) | design default, unverified |
| Compose | `docker compose version` 2.24.0 or later | design default, unverified |
| Free disk | 2 GiB for the data home, 10 GiB for Docker's images and volumes | design defaults, unverified |
| Ports | 8501, 8502, 4317, 4318, and 8503 free on `127.0.0.1` | probed with a throwaway container; on a running project, every port it does not already publish itself is still probed |
| Folders | each workspace and the transcripts folder exist and mount read-only | probed with a throwaway container |

The memory, Compose, and disk thresholds are design defaults in the setup
scripts and `crewdash-svc admin checks`; they are marked unverified.

To collect from Claude Code you also need Claude Code itself (`claude` on
`PATH`). `curl` on the host is used by the plugin's SessionStart hook and by
`crewdash notify`; `crewdash doctor` warns when it is missing.

Not supported: Windows containers, Docker Desktop's Hyper-V backend, rootless
Docker, and Podman. Preflight refuses Windows containers and warns that rootless
Docker and Podman are untested.

### macOS

- Install Docker Desktop and start it; wait until it reports that the engine is
  running.
- The workspace folders and `~/.claude/projects` are mounted read-only into a
  container. They must be shared with Docker Desktop (Settings > Resources >
  File sharing). `/Users` is shared by default.
- If Docker reports less than 4 GiB, raise it in Settings > Resources > Memory.

### Linux

- Install Docker Engine with the Compose plugin for your distribution (the
  plugin package is `docker-compose-plugin`), or Docker Desktop for Linux.
  Docker documents Engine packages for CentOS, Debian, Fedora, RHEL, Ubuntu,
  and Raspberry Pi OS, plus static binaries.
- Start the engine, and to use `docker` without `sudo`, join the `docker`
  group. These are the commands the setup script prints when Docker is not
  reachable:

  ```sh
  sudo systemctl start docker
  sudo groupadd docker
  sudo usermod -aG docker $USER
  newgrp docker
  ```

  **The `docker` group grants root-level privileges to the user.** Anyone in it
  can control the host through Docker; add only your own account.
- The services run as your UID and GID (written to the Compose `.env` at
  install), so files they write under the data home stay yours. The workspace
  and transcripts folders must be readable by your UID.
- **SELinux.** When `getenforce` reports `Enforcing` (or
  `/sys/fs/selinux/enforce` reads `1`), the setup script adds
  `compose.selinux.yaml`, which sets `security_opt: label=disable` on every
  service that bind-mounts host paths. It never uses the `:z` or `:Z` mount
  options, because they relabel your own files (and `:Z` on a system folder can
  make the host unusable). A dry run shows the note
  `SELinux enforcing; compose.selinux.yaml is added and host files are never relabeled`.

### Windows

Two ways, both with Docker Desktop running Linux containers:

- **PowerShell with `setup.ps1`** (PowerShell 5.1 or 7). Docker Desktop must
  use the WSL 2 based engine (Settings > General > Use the WSL 2 based engine)
  with WSL 2.1.5 or later. Update WSL with:

  ```powershell
  wsl --update
  ```

- **Inside a WSL 2 distribution with `setup.sh`.** Turn on Docker Desktop's
  WSL integration for the distribution (Settings > Resources > WSL
  integration), and remove any Docker Engine installed inside WSL first. Then
  follow the macOS and Linux steps from the distribution's shell. Keep the
  workspace inside the distribution or on a drive Docker Desktop shares.

On Windows the services run as a fixed non-root ID (10001), because bind mounts
carry no Unix ownership there, and the data home gets an ACL that grants only
your user (set with `icacls`). The end-to-end Windows install (bind-mount path
syntax, ownership as seen in the containers) is unverified until it is run on a
Windows machine; see [verifying an install](#verifying-an-install).

## Install

Clone the repository, then run the setup script from the clone. `install` is
the default command, and every step is safe to re-run.

macOS, Linux, and WSL 2:

```sh
git clone https://github.com/GSA/crewdash.git
cd crew-dash
sh scripts/setup.sh install --workspace <dir>
```

Windows PowerShell:

```powershell
git clone https://github.com/GSA/crewdash.git
cd crew-dash
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1 install -Workspace <dir>
```

`--workspace` (`-Workspace`) names a folder that holds Clubhouse-style projects
with `runs/<workflow>/<run-id>/events.jsonl` and `data/run.json`; repeat it for
more than one root (PowerShell takes a comma-separated list). It is optional:
runs declared with `crewdash claude --workflow` or `crewdash run open` reach
the dashboard from any folder
([declared runs](#declared-runs-crewdash-run-open-and-crewdash-run-close)),
and a workspace root is needed only for ledgers and `data/run.json` records
that a workflow writes itself. On a first
install the transcripts folder defaults to `~/.claude/projects` when it exists;
pass `--transcripts <dir>` to use another one.

Preview everything first with `--dry-run` (`-DryRun`). The plan prints one
`docker` command per line with host paths as placeholders (`<DATA_HOME>`,
`<REPO>`, `<WORKSPACE_1>`, `<TRANSCRIPTS>`). Read-only preflight probes still
run; nothing is created, pulled, built, or started.

```sh
sh scripts/setup.sh install --workspace <dir> --dry-run
```

What `install` does, in order (the same steps and order in both scripts):

1. **Preflight** through Docker: engine OS, architecture, and memory from
   `docker info`; the Compose version; each port published on `127.0.0.1` in a
   throwaway container; each workspace and the transcripts folder mounted
   read-only into one.
2. **Data home**: creates it (mode 0700, or a user-only ACL on Windows) and
   copies `docker/images.lock` into it.
3. **App image**: builds `crewdash:local` (`<project>:local` for another
   `--project`) from `docker/Dockerfile` with the hash-locked requirements, or
   pulls the image named by `--image`.
4. **Admin**: runs the one-shot `admin` container (no network, only the data
   home mounted) for the in-container checks (`data_home_writable`,
   `data_home_free`, `docker_free`), then `render` (writes `crewdash.yaml`, the
   Compose `.env` and overrides, `claude.env`, and copies the Compose files,
   configs, and hook plugin out of the image) and `secrets` (ClickHouse
   passwords and the Ed25519 audit key, created once and never rotated).
5. **Pull** the collector and ClickHouse images by digest.
6. **Migrate** the store.
7. **Start** the stack with `docker compose up -d --wait`.
8. **Install the command**: copies the script to `<data home>/bin/crewdash`
   (`crewdash.ps1` plus a `crewdash.cmd` shim on Windows).

At the end it prints the dashboard and API addresses. The script never edits
shell profiles or `PATH`; add the command yourself (the default data home is
`~/.crewdash`):

```sh
export PATH="$HOME/.crewdash/bin:$PATH"
crewdash status
crewdash doctor
```

```powershell
$env:Path = "$HOME\.crewdash\bin;" + $env:Path
crewdash.cmd status
crewdash.cmd doctor
```

Then open the dashboard at <http://127.0.0.1:8501/>. The checkout is not
needed to run the stack; keep it for upgrades and for the teardown scripts,
which are not installed into the data home.

## The crewdash command

`crewdash` is the same script that installed the stack (`scripts/setup.sh`, or
`scripts/setup.ps1` on Windows). It runs `docker` commands and simple file
operations only; every step that needs logic runs in the one-shot `admin`
container. `crewdash --help` (`crewdash.cmd help` on Windows) prints:

```sh
crewdash --help
```

| Command | What it does |
|---|---|
| `install` | take a clean data home to a healthy stack (the default command); `install --client <host> [--spool <dir> \| --token-file <file>]` writes a [client-only data home](#a-client-only-install-no-docker) instead |
| `upgrade` | back up, rebuild or pull, migrate, restart; roll back on failure |
| `uninstall [--purge [--yes]]` | stop and remove the services; `--purge` also deletes data after a backup and a typed `yes` (`--yes` skips the prompt) |
| `up`, `down` | start or stop the services |
| `status [--json]` | service health (exit 5 when a service is not healthy) |
| `logs [service]` | service logs |
| `doctor [--json]` | diagnose the installation (exit 11 when a check fails) |
| `backfill` | re-ingest every configured source (idempotent) |
| `backup` | write a store backup into the data home |
| `restore [backup]` | restore a backup (the newest by default) |
| `audit verify` | verify the audit archive offline (exit 10 on failure) |
| `claude [--run <id>] [--workflow <slug>] [-- <claude args>]` | start Claude Code with telemetry, the hook plugin, and a session tag (`CREW_SESSION_TAG`); with `--workflow`, open the workflow's run in the current folder or join its open run |
| `notify` | desktop notifications for pushed alerts |
| `run open <slug> [<id>] [--status running]` | declare a run from the project folder: create `runs/<slug>/<id>/` and append `run_start` to its ledger; inside a `crewdash claude` session, also claim the run for that session ([declared runs](#declared-runs-crewdash-run-open-and-crewdash-run-close)) |
| `run close <slug> <id> [--status complete\|failed\|blocked\|abandoned]` | append `run_end` to a declared run's ledger and close its claim |
| `runlog event --run-dir <dir> --step <step> --event <event> --message <text> [--level <level>] [--detail '<json object>']` | append one line to `<dir>/events.jsonl` (the detail is appended as given, not validated as JSON) |
| `help` | print the usage text |

| Option (`setup.sh`) | `setup.ps1` | Meaning |
|---|---|---|
| `--data-home <dir>` | `-DataHome <dir>` | data home (default `~/.crewdash`) |
| `--workspace <dir>` | `-Workspace <dir>[,<dir>...]` | workspace root to mount read-only; repeatable |
| `--transcripts <dir>` | `-Transcripts <dir>` | Claude Code transcripts (default `~/.claude/projects`) |
| `--ports ui=<n>,api=<n>,otlp_grpc=<n>,otlp_http=<n>` | `-Ports ...` | host ports; the intake port stays 8503 |
| `--image <ref>` | `-Image <ref>` | pull this app image instead of building one |
| `--offline` | `-Offline` | build from `.wheels/` and skip pulls |
| `--dry-run` | `-DryRun` | print the plan; change nothing |
| `--project <name>` | `-Project <name>` | Compose project (default `crewdash`); see [a second install](#a-second-install-drills-and-tests) |
| `--purge` | `-Purge` | `uninstall` only: back up, confirm, delete data |
| `--yes` | `-Yes` | `uninstall --purge` only: skip the typed `yes` confirmation; without `--purge` it is a usage error (exit 2) |
| `--json` | `-Json` | `status` and `doctor` only: machine-readable output |
| `--run <id>` | `-Run <id>` | `claude` only: sets `crew.run.id`; with `--workflow`, names the run to open or join (a closed run is refused, exit 3) |
| `--workflow <slug>` | `-Workflow <slug>` | `claude` only: sets `crew.workflow` and declares the run before `claude` starts (joins the newest open run of the workflow in the current folder, else opens one); exports `CREW_WORKFLOW`, `CREW_RUN_ID`, `CREW_RUN_DIR` |
| `--status <status>` | `-Status <status>` | `run open` (`running` only) and `run close` (`complete`, the default, `failed`, `blocked`, `abandoned`) |
| `--run-dir <dir>` | `-RunDir <dir>` | `runlog event` only: the run folder, relative to the current folder or absolute; it must exist |
| `--step <step>` | `-Step <step>` | `runlog event` only: `run` or `step-NN` (two or more digits) |
| `--event <event>` | `-Event <event>` | `runlog event` only: one of the ledger events (`run_start`, `run_end`, `step_start`, `step_end`, `batch_start`, `batch_complete`, `gate_requested`, `gate_resolved`, `artifact_written`, `item_complete`, `check_result`, `retry`, `error`, `budget`, `handoff`, `note`) |
| `--message <text>` | `-Message <text>` | `runlog event` only: one line of text |
| `--level <level>` | `-Level <level>` | `runlog event` only: `debug`, `info` (default), `warn`, or `error` |
| `--detail '<json object>'` | `-Detail '<json object>'` | `runlog event` only: appended as given; it must start with `{` and end with `}` and is not validated further |
| `-h`, `--help` | `help` | print the usage text |

Which data home a command uses, in order:

1. `--data-home` (`-DataHome`);
2. the installed copy's own data home: a command run as
   `<data home>/bin/crewdash` uses `<data home>/bin/..` when that folder holds
   `compose/compose.yaml`;
3. `$CREWDASH_HOME`;
4. `~/.crewdash`.

Which Compose project, in order: `--project` (`-Project`), then the
`CREWDASH_PROJECT` value rendered into the chosen data home's
`compose/.env`, then the `CREWDASH_PROJECT` variable, then `crewdash`. So an
installed copy acts on its own data home and project even when
`CREWDASH_HOME` or `CREWDASH_PROJECT` names another install. Paths that
contain a newline, tab, or comma are refused. `--run` and `--workflow`, and
the `<slug>` and `<id>` of `run open` and `run close`, accept letters,
digits, and `. _ : / -` only (a slug or id may not hold a `.` or `..` path
part).

When more than one install exists on the machine, passing `--data-home` and
`--project` explicitly on every command is still good practice.

Some examples:

```sh
crewdash status --json
crewdash logs <service>
crewdash install --ports ui=9501,api=9502
crewdash uninstall --dry-run
```

Exit codes (from `contracts/cli.yaml`):

| Code | Meaning |
|---|---|
| 0 | success |
| 1 | unexpected failure (the message says what failed) |
| 2 | usage error (unknown command or option, or a `run` or `runlog` argument outside its contract) |
| 3 | preflight failed (the message names the check and the fix), or a `run`, `runlog`, or `claude --workflow` command refused: the run is already open or closed, or the run folder does not exist |
| 4 | Docker unreachable or Compose v2 missing |
| 5 | services not healthy within the wait budget |
| 6 | migration failed (an upgrade has rolled back) |
| 7 | rollback failed (restore manually from `backups/`) |
| 8 | not installed (no data home or no crewdash Compose project) |
| 9 | aborted (the `--purge` confirmation was declined) |
| 10 | audit verification failed |
| 11 | doctor found problems |

The data home (`~/.crewdash` by default, never inside the repository) holds:

| Path | Contents |
|---|---|
| `crewdash.yaml` | your settings (see `config/crewdash.example.yaml`) |
| `claude.env` | the telemetry variables `crewdash claude` exports |
| `bin/` | the installed `crewdash` command |
| `compose/` | the rendered Compose files, `.env`, configs, and `secrets/` (0700) |
| `plugin/crewdash-hooks/` | the hook plugin that `crewdash claude` loads |
| `spool/hooks/`, `spool/otlp/` | redacted hook and OTLP lines waiting to be sealed |
| `spool/claims/` | one `<tag>.json` per `crewdash claude` session that declared a run (`--workflow`, or `crewdash run open` inside the session) ([declared runs](#declared-runs-crewdash-run-open-and-crewdash-run-close)); the folder is 0700 |
| `spool/runs/` | mirrored ledgers: `<name>/runs/<slug>/<id>/events.jsonl` for each project folder under no workspace root that a `crewdash run`, `runlog`, or `claude --workflow` command declared from; ingest reads them as one more root |
| `spool/uploads/` | runs that client installs uploaded with a client token: `runs/<scope>/runs/<slug>/<id>/events.jsonl`, `claims/<tag>.json`, and `accepted.jsonl` (one line per accepted upload, no content); the folder is 0700 ([uploading runs](#uploading-runs-with-a-client-token)) |
| `tokens/` | `client_tokens.json`: the client tokens' names, scopes, and SHA-256 digests (0700, read-only in the intake) |
| `client-tokens/` | made by `crewdash client-token new`: `<name>.token` (0600) to hand to a client; `revoke` deletes it |
| `watermarks/` | ingest byte offsets |
| `audit/` | the hash-chained, signed audit archive |
| `keys/` | the audit signing key (0600) and its public half |
| `backups/` | store backups |
| `logs/` | the notifier's resume state, and `logs/det06/`: the evidence `crewdash doctor` collects for its DET-06 self-check (see [OPERATIONS.md](OPERATIONS.md#doctor)) |

ClickHouse data and the collector's queue live in the named volumes
`crewdash_clickhouse`, `crewdash_clickhouse_logs`, and `crewdash_otelcol`
(`<project>_clickhouse` and so on for another `--project`), not in the data
home.

## Ports

| Port | Service | Changeable |
|---|---|---|
| 8501 | dashboard (`ui`) | `--ports ui=<n>` |
| 8502 | machine API (`api`), `/v1/health` | `--ports api=<n>` |
| 4317 | OTLP gRPC (`collector`) | `--ports otlp_grpc=<n>` |
| 4318 | OTLP HTTP (`collector`) | `--ports otlp_http=<n>` |
| 8503 | hook intake (`intake`) | fixed for the default project, because a hook URL takes no variables; only another `--project` accepts `--ports intake=<n>` |

Every published port binds `127.0.0.1` only. ClickHouse (8123 HTTP, 9000
native) and the collector's health check stay on the internal `backend`
network and publish nothing. When you change the OTLP gRPC port, `claude.env`
follows it; a telemetry block you copied into `~/.claude/settings.json` does
not, so update it too.

## Reaching crew-dash from another container

Use this when a client, such as Claude Code, runs in a different Docker
container on the same Docker host as the crew-dash stack. Every published port
binds `127.0.0.1` on the **host**, so `127.0.0.1` inside the client container
is the container itself and every port refuses the connection. Docker Desktop
(macOS, Windows) provides the name `host.docker.internal` for the host. Use it
in place of `127.0.0.1`:

| What | URL from the client container |
|---|---|
| Dashboard | `http://host.docker.internal:8501/` |
| Machine API | `http://host.docker.internal:8502/v1/health` |
| Hook intake | `POST http://host.docker.internal:8503/v1/hooks` |
| OTLP HTTP | `POST http://host.docker.internal:4318/v1/traces` (also `/v1/metrics`, `/v1/logs`) |
| OTLP gRPC | `host.docker.internal:4317` |

Things that differ from a same-host setup:

- **The API checks the `Host` header.** The dashboard, hook intake, and
  collector answered a `host.docker.internal` Host header, but the API on 8502
  answers it with `400 The Host header is not allowed` (the DNS-rebinding
  protection in [SECURITY.md](SECURITY.md)). Send an allowed Host header:

  ```sh
  curl -H "Host: 127.0.0.1:8502" http://host.docker.internal:8502/v1/health
  # {"status":"ok","version":"0.1.0",...}
  ```

  The allowlist defaults to `127.0.0.1` and `localhost`. The code also reads
  `CREWDASH_ALLOWED_HOSTS` (comma-separated) and an `allowed_hosts` setting
  (`src/crewdash/config.py`). Adding `host.docker.internal` there should let
  clients skip the header override. That route is untested, and widening the
  allowlist weakens the protection, so prefer the header.
- **The hook plugin and `claude.env` point at `127.0.0.1`.** The plugin posts to
  `http://127.0.0.1:8503/v1/hooks` and the OTLP exporters default to
  `127.0.0.1:4317`/`4318`. Inside another container those targets do not
  reach crew-dash. A [client-only install](#a-client-only-install-no-docker)
  writes both with the stack's host name instead.
- **Where the name works.** `host.docker.internal` exists by default on Docker
  Desktop. On Linux Docker Engine, start the client container with
  `--add-host=host.docker.internal:host-gateway` (or the Compose
  `extra_hosts` equivalent). If your Docker setup behaves differently,
  fall back to the host's gateway address.
- **Smoke-testing without writing data.** A `GET` on `/v1/hooks` returns `405`
  and a `GET` on the OTLP `/v1/traces` returns `405` ("supported: [POST]"). That
  confirms the route exists. A `404` on `/` of either service is normal: nothing is
  served at the root. An empty `{}` JSON POST to `/v1/traces` returns
  `200 {"partialSuccess":{}}` and carries no spans. Do not POST to
  `/v1/hooks` to test, because it records a real event in the audit archive.

Verified from a Claude Code container on Docker Desktop: the dashboard
returned 200, `/v1/health` returned 200 with the Host override, and the hook
intake and OTLP HTTP endpoints answered as above. Telemetry and hook delivery
from the client container were not tested.

## A client-only install (no Docker)

Use this to run Claude Code sessions on a machine that does not run the stack,
typically a container on the stack's Docker host (the case above). The stack's
ports listen on the host's `127.0.0.1` only, so another machine reaches them
only through a tunnel the operator sets up (for example SSH local forwards of
ports 8502, 8503, 4317, and 4318, then `--client 127.0.0.1`). `install --client <host>` writes a client
data home and runs no Docker command, so the client needs only `sh`, `curl`,
Claude Code, and a crew-dash checkout:

```sh
git clone https://github.com/GSA/crewdash.git
cd crewdash
sh scripts/setup.sh install --client host.docker.internal
export PATH="$HOME/.crewdash/bin:$PATH"
crewdash doctor
```

The client data home (`~/.crewdash` unless `--data-home` names another) holds:

| File | What it is |
|---|---|
| `crewdash.yaml` | `mode: client`, the stack's host and ports, the checkout it came from, and any `--workspace` roots |
| `claude.env` | the variables `crewdash claude` exports, rendered from `contracts/otel_mapping.yaml` as on the stack, with `OTEL_EXPORTER_OTLP_ENDPOINT=http://<host>:4317` |
| `plugin/crewdash-hooks/` | the hook plugin, posting to `http://<host>:8503/v1/hooks`; its HTTP hooks become `curl` command hooks, because Claude Code blocks HTTP hooks whose host resolves to a private or link-local address (as `host.docker.internal` does) and allows only loopback |
| `spool/` | run claims and ledger mirrors: a link to the stack's spool with `--spool`, otherwise a local folder |
| `client-token.header` | with `--token-file`: the client token, as the `Authorization` header `curl` reads from the file (0600) |
| `uploads/` | with `--token-file`: per run, the ledger length the stack holds |
| `bin/crewdash` | the setup script |

What reaches the dashboard depends on what the client shares with the stack:

| Shared | Sessions (telemetry, hooks, tool calls, cost) | Runs (steps, gates, attribution) |
|---|---|---|
| network only | yes | no: claims and ledgers stay on the client |
| network and the stack's spool (`--spool`) | yes | yes, as a mirrored project named after the project folder |
| network and a client token (`--token-file`) | yes | yes, uploaded, as the project the token's scope names |
| network and a stack workspace root mounted at the same relative path (`--workspace`) | yes | yes, read in place |

Runs travel through files because ingest reads them from disk: ledgers from
the workspace roots and the spool's mirrors, claims from `spool/claims`
([declared runs](#declared-runs-crewdash-run-open-and-crewdash-run-close)).
To share the spool with a client container, start the container with the
stack's spool mounted, then pass its path:

```sh
docker run ... -v "$HOME/.crewdash/spool:/crewdash-spool" ...
# inside the container:
sh scripts/setup.sh install --client host.docker.internal --spool /crewdash-spool
```

The stack's `spool/claims` folder is mode 0700; the client must write it as
the same user. On Docker Desktop, bind mounts map ownership, so this works by
default; on Linux Docker Engine, run the client container as the host user
that owns the data home.

### Uploading runs with a client token

When no folder can be shared, the client can upload its runs to the intake
instead. On the stack's host, make a token for the client; its scope is the
project name the client's runs appear under (default: the name):

```sh
crewdash client-token new --name caio-box --scope caio_role_analysis
# writes <data home>/client-tokens/caio-box.token (0600), shown nowhere else
```

Copy that file to the client (for example with `docker cp`), install with it,
and delete the copy:

```sh
sh scripts/setup.sh install --client host.docker.internal --token-file /tmp/caio-box.token
rm /tmp/caio-box.token
crewdash doctor     # the uploads check names the token's scope
```

Then `run open`, `runlog event`, `run close`, and `crewdash claude
--workflow` in a project folder outside every `--workspace` root send the
ledger's new complete lines to `POST /v1/runs/ledger` and the session's claim
to `POST /v1/runs/claim`, in place of the local mirror. The intake checks
each line against `contracts/event.schema.json`, appends only at the length it
holds (a repeated upload is answered 409 with that length, so nothing is
doubled), refuses lines after `run_end`, and writes under its own
`spool/uploads/runs/<scope>/` and `spool/uploads/claims/`, where ingest reads
them like mirrored runs. The scope comes from the token, never from the
client, so a client can write only its own project, and a claim is filed only
for a run that client uploaded. When the stack is unreachable the commands
warn and carry on; `crewdash sync` in the project folder later uploads what is
missing.

`crewdash client-token list` shows names and scopes (never tokens);
`crewdash client-token revoke --name caio-box` stops accepting a token, and its
uploaded runs stay. Uploads are off, and the paths answer 404, while no
unrevoked token exists. `--spool` and `--token-file` are two ways to share
runs; a client uses one.

In a client data home:

- `status` and `doctor` (both take `--json`) check the files, the plugin's
  target, `curl` and `claude` on `PATH`, the stack's API (with an allowed
  `Host` header), the intake and OTLP HTTP endpoints (a `GET` answers 405), the
  OTLP gRPC port, the client token (when there is one), and the spool. `doctor` exits 11 and `status` exits 5 when a
  check fails. No check writes to the stack.
- `claude`, `run`, `runlog`, and `notify` work as on the stack's host. Pass the
  same `--workflow` slug in every session of a run. With a token, `sync`
  uploads the current folder's runs the stack does not hold yet.
- `install` without `--client` refreshes the client from the checkout it
  recorded (after `git pull`); `install --client <host>` changes the host, and
  `--ports` the stack's ports.
- `uninstall` removes the client files and the spool link, never the shared
  spool; a local spool is kept until `uninstall --purge`. The teardown scripts
  need Docker and are for stack installs; remove a client with
  `uninstall --purge`.
- `upgrade`, `up`, `down`, `logs`, `backfill`, `backup`, `restore`, `audit`,
  and `client-token` are refused (exit 2); run them on the stack's host.

`install --client` is in `scripts/setup.sh` only; `setup.ps1` has no client
mode. Verified from a Claude Code container on Docker Desktop: the install,
every `doctor` check, `run open`, `runlog event`, and `run close` with the
ledger mirrored to a local and to a linked spool, and a `crewdash claude`
session whose hooks all ran (none blocked) and which the API then listed.
Token uploads were verified against the intake run locally (not yet against
a running stack): open, log, close, a stopped intake then `sync`, a lost
offset file, and a revoked token.

## A second install: drills and tests

`--project <name>` (`-Project`, or `CREWDASH_PROJECT`) runs a separate Compose
project next to a live install, for drills and tests. The name scopes the
containers (`<project>-<service>-1`), the named volumes (`<project>_clickhouse`,
`<project>_clickhouse_logs`, `<project>_otelcol`), and the app image tags
(`<project>:local`, `<project>:rollback`), so the second install never touches
the live stack. Give it its own data home and its own ports. A name starts with
a lowercase letter or a digit, uses lowercase letters, digits, `-`, and `_`,
and has at most 63 characters.

Only a project other than `crewdash` accepts `intake=<n>` in `--ports`. Claude
Code's hooks always post to port 8503, so they do not reach a moved intake;
preflight says so. Preview a drill install with:

```sh
crewdash install --project drill --data-home <data-home> \
  --ports ui=9501,api=9502,otlp_grpc=9317,otlp_http=9318,intake=9503 --dry-run
```

Then pass the same `--project` and `--data-home` to every later command for
that install (see the advice above about more than one install).

## Collection modes

Claude Code telemetry is switched on per process by environment variables;
project settings files cannot set the exporter variables, so they come either
from `crewdash claude` or from your user settings.

### Per session (default): `crewdash claude`

Nothing to configure. Start each session you want collected through the
command:

```sh
crewdash claude
crewdash claude --workflow <slug>
crewdash claude --workflow <slug> --run <run-id>
crewdash claude -- <claude-args>
```

```powershell
crewdash.cmd claude
crewdash.cmd claude -Workflow <slug>
crewdash.cmd claude -Workflow <slug> -Run <run-id>
```

On Windows, `crewdash.cmd` runs `crewdash.ps1` through
`powershell -File`, which does not accept a bare `--`: Claude Code options
that start with two dashes (`--model opus`) pass through as further
positional arguments, and a single-dash option such as `-p` is taken for one
of the script's own parameters. From a PowerShell prompt,
`<data home>\bin\crewdash.ps1 claude -Workflow <slug> -- <claude-args>`
passes everything after `--` to `claude`.

It exports the variables in `<data home>/claude.env` (telemetry on, OTLP to
`127.0.0.1:4317`, every content-logging switch off), gives the session a tag
(`CREW_SESSION_TAG`, 16 lowercase hex characters drawn fresh from
`/dev/urandom`, or the system's random number generator on Windows), adds
`crew.session.tag=<tag>` and, when given, `crew.workflow=<slug>` and
`crew.run.id=<run-id>` to `OTEL_RESOURCE_ATTRIBUTES`, and starts
`claude --plugin-dir <data home>/plugin/crewdash-hooks`, which loads the hook
plugin for that session only. Arguments after `--` go to `claude` unchanged,
and its exit code is passed through. The dry run shows the tag as
`<session-tag>`.

With `--workflow <slug>`, the command also declares the run before it starts
`claude`, from the current folder, as `crewdash run open` would
([next section](#declared-runs-crewdash-run-open-and-crewdash-run-close)):
it joins the newest open run of that workflow in the folder's
`runs/<slug>/` (a `run_start` line and no `run_end` line), or opens a new
one, and writes the session's claim, so the dashboard lists the workflow
from the session's first event. `--run <run-id>` names the run instead: it
is opened when its ledger has no `run_start` line, joined when it is open,
and refused (exit 3) when it holds `run_end`. A joined run gets nothing
appended to its ledger. The run stays open when `claude` exits, so a later
session started the same way joins it; close it with `crewdash run close`.
The session's environment names the run for the agent: `CREW_WORKFLOW`,
`CREW_RUN_ID`, and `CREW_RUN_DIR` (the run folder's absolute path), and
`crewdash run open <slug>` run from the same folder inside the session
reports that run instead of opening another. `--run` without `--workflow`
only sets `crew.run.id`.

A session joins a run by a declaration (the claim) first, then by these
launch attributes, then by its working folder and time window.

### Tracking a workflow run, step by step

For a run to show on the dashboard with every session, sub-agent, tool call,
and step attributed to it:

1. **Start each session from the project folder with the workflow's slug.**
   The folder can be anywhere; no workspace root is needed.

   ```sh
   crewdash claude --workflow <slug> -- <claude-args>
   ```

   ```powershell
   crewdash.cmd claude -Workflow <slug>
   ```

   The first session opens the run (`runs/<slug>/<YYYY-MM-DD-N>/`) and every
   later session started the same way while the run is open joins it, so a
   resumed or handed-off workflow stays one run. The command prints
   `crewdash: run <slug>/<id> opened in <folder>` (or `joined`) before
   Claude Code starts.
2. **Inside the session the run is already open.** The agent finds it in
   `CREW_WORKFLOW`, `CREW_RUN_ID`, and `CREW_RUN_DIR` and must not open
   another; the hook plugin's `crewdash-run` skill tells it so, and a
   `crewdash run open <slug>` from the same folder only reports the open run.
3. **Log the steps.** The run page's steps, gates, and efficiency panels come
   from these lines; without them the run shows its sessions and totals
   only. Inside the session `--run-dir "$CREW_RUN_DIR"` works from any
   folder.

   ```sh
   crewdash runlog event --run-dir runs/<slug>/<id> --step step-01 --event step_start --message "Step 1 - plan the work"
   crewdash runlog event --run-dir runs/<slug>/<id> --step step-01 --event step_end --message "Step 1 done"
   ```

4. **Close the run when the workflow ends.** Until then it shows as running,
   and the next `crewdash claude --workflow <slug>` joins it.

   ```sh
   crewdash run close <slug> <id> --status complete
   ```

5. **Check it.** Open <http://127.0.0.1:8501/>: the Overview's "Running
   now" lists the run within about 10 s, and the session's page shows
   attribution `declared`. `crewdash doctor` should report no problems.

What is not tracked, and the fix:

| Situation | What crew-dash sees | Fix |
|---|---|---|
| Session started with plain `claude` | the transcript only: no tool calls, cost, or run | start it with `crewdash claude --workflow <slug>`, or apply the [every-session mode](#every-session-user-settings-and-the-plugin) and declare the run with `crewdash run open <slug>` |
| `crewdash claude` without `--workflow` | the session, but no run until the agent runs `crewdash run open <slug>` | add `--workflow <slug>` |
| `--run <id>` without `--workflow` | an attribute only; no run unless that run's ledger already exists | use `--workflow <slug> --run <id>` |
| A workflow appends to `events.jsonl` itself, in a folder under no workspace root | its own lines arrive at the next `crewdash run`, `runlog`, or `claude --workflow` command; `data/run.json` never | log through `crewdash runlog event`, or install with `--workspace <dir>` naming a parent folder so ingest reads the project in place |
| The run is never closed | it shows as running indefinitely | `crewdash run close <slug> <id> --status <status>` |
| A different slug in each session (`upgrading-references`, then `upgrading-kg-references`) | two workflows | use one slug per workflow; it names the `runs/<slug>/` folder |

### Declared runs: `crewdash run open` and `crewdash run close`

A run opened from inside a `crewdash claude` session is attributed to that
session as "declared", ranked above the resource-attribute and folder rules.
From the project folder (the folder that holds, or will hold, `runs/`), the
agent, or you, runs:

```sh
crewdash run open <slug>
crewdash runlog event --run-dir runs/<slug>/<id> --step step-01 --event step_start --message "Step 1 - plan the work"
crewdash run close <slug> <id> --status complete
```

```powershell
crewdash run open <slug>
crewdash runlog event -RunDir runs/<slug>/<id> -Step step-01 -Event step_start -Message "Step 1 - plan the work"
crewdash run close <slug> <id> -Status complete
```

`run open` creates `runs/<slug>/<id>/` and `runs/<slug>/<id>/data/`, appends
one `run_start` line to `runs/<slug>/<id>/events.jsonl` (the ledger line
format of `contracts/event.schema.json`; `<id>` defaults to `<UTC date>-N`,
one more than the day's run folders, or pass it as a second argument), and,
when `CREW_SESSION_TAG` is set in the environment (it is in every command the
agent runs inside a `crewdash claude` session), writes the claim
`<data home>/spool/claims/<tag>.json` naming the project, the project folder,
the workflow, the run id, and the open time. Ingest reads the claims and
attributes the session's hooks, telemetry, and sub-agents to that run. Outside
a session the ledger is still written and the command says that no session is
attributed. `run close` appends `run_end` with the status (`complete` by
default; `failed`, `blocked`, or `abandoned`) and closes the claim.
`runlog event` appends any one ledger line; `--step` is `run` or `step-NN`,
`--event` one of the schema's event names, `--message` one line, `--level`
`info` by default, and `--detail` a JSON object appended as given (it is not
validated beyond its braces). None of the three needs Docker or Python on the
host; they refuse (exit 3) a run that is already open or closed and a run
folder that does not exist, and exit 2 for a slug, id, step, event, level, or
detail outside the contract. The hook plugin ships the `crewdash-run` skill,
which tells the agent to run these commands when it executes a workflow file.

The project folder does not need to be under a workspace root. Ingest reads
the ledgers under the workspace roots itself; for a folder under none, the
three commands (and `claude --workflow`) also keep a copy of the ledger in
`<data home>/spool/runs/<name>/runs/<slug>/<id>/events.jsonl`, where `<name>`
is the folder's name with characters other than letters, digits, and
`. _ -` (and a leading `.`) replaced by `_`. Ingest reads that copy with the
other spools, so the run reaches the dashboard with no `--workspace` at all;
its project is `<name>`. Each command brings the copy up to date with the
ledger, so lines a workflow appends to `events.jsonl` itself reach the
dashboard at the next `crewdash` command. Two limits: `data/run.json` records
are read only under a workspace root, and two folders of the same name outside
the roots share one project.
In a client install with a token, the commands upload the new lines to the
stack instead of keeping the copy, and the project is the token's scope
([uploading runs](#uploading-runs-with-a-client-token)).

### Every session: user settings and the plugin

To collect every Claude Code session without the wrapper, add the telemetry
variables to the `env` block of `~/.claude/settings.json` and install the hook
plugin. The values are the ones in `<data home>/claude.env`:

```json
"env": {
  "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
  "OTEL_METRICS_EXPORTER": "otlp",
  "OTEL_LOGS_EXPORTER": "otlp",
  "OTEL_TRACES_EXPORTER": "otlp",
  "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1",
  "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc",
  "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4317",
  "OTEL_METRIC_EXPORT_INTERVAL": "10000",
  "OTEL_LOGS_EXPORT_INTERVAL": "5000",
  "OTEL_LOG_USER_PROMPTS": "0",
  "OTEL_LOG_ASSISTANT_RESPONSES": "0",
  "OTEL_LOG_TOOL_DETAILS": "0",
  "OTEL_LOG_TOOL_CONTENT": "0"
}
```

- `OTEL_LOG_ASSISTANT_RESPONSES` falls back to `OTEL_LOG_USER_PROMPTS` when
  unset, so it is set to `0` explicitly. Leave `OTEL_LOG_RAW_API_BODIES` unset
  (unset is off). Never set any of these switches to `1`.
- The two interval names are the standard OpenTelemetry SDK variables; the
  Claude Code documentation read for this release does not restate them
  (unverified). Without them Claude Code exports metrics every 60 s and logs
  every 5 s.
- Exporter variables in a repository's `.claude/settings*.json` are ignored;
  they must be in user or managed settings or in the launch environment.

Then install the plugin for every session ([next section](#installing-the-hook-plugin)).
In this mode a session is attributed to a run by its working folder and time
window; to attribute it explicitly, start it with the attributes in the
environment:

```sh
OTEL_RESOURCE_ATTRIBUTES=crew.workflow=<slug>,crew.run.id=<run-id> claude
```

Use one mode at a time. With the plugin installed for every session,
`crewdash claude` would load a second copy of it through `--plugin-dir`; how
Claude Code treats two copies of one plugin is unverified.

Claude Code deletes transcripts after `cleanupPeriodDays` (30 by default). If
transcript import might miss a day, raise it in `~/.claude/settings.json`, for
example `"cleanupPeriodDays": 90`.

## Installing the hook plugin

The repository is a Claude Code plugin marketplace named `crew-dash`
(`.claude-plugin/marketplace.json`) that carries one plugin, `crewdash-hooks`.
The plugin posts each hook's JSON to the intake on
`http://127.0.0.1:8503/v1/hooks` with a short timeout; SessionStart, which
accepts only command hooks, posts through an asynchronous `curl` command. When
the stack is down, a failed hook is a non-blocking error and the session
carries on. No plugin code runs on the host.

From a local clone:

```sh
claude plugin marketplace add <clone>
claude plugin install crewdash-hooks@crew-dash
```

Once the repository is published on GitHub, from anywhere:

```sh
claude plugin marketplace add GSA/crewdash
claude plugin install crewdash-hooks@crew-dash
```

Inside a Claude Code session the same steps are slash commands:

```text
/plugin marketplace add GSA/crewdash
/plugin install crewdash-hooks@crew-dash
```

`claude plugin validate` checks the marketplace and plugin from local files
only. The per-session mode needs none of this: `crewdash claude` loads the data
home's copy with `--plugin-dir`. To remove the plugin, use Claude Code's
`/plugin` menu (the exact uninstall subcommand is unverified here).

## Starting on login

The services use `restart: unless-stopped`, so they come back whenever Docker
does.

- macOS and Windows: turn on Docker Desktop's start-at-login setting in
  Settings > General (the exact label is unverified here).
- Linux: start Docker Engine on boot. Docker's post-install guide enables both
  units:

  ```sh
  sudo systemctl enable docker.service containerd.service
  ```

`crewdash down` removes the containers, so they stay down until
`crewdash up`, even after a restart.

## Upgrade

Update the checkout (for example with `git pull`), then run `upgrade` from it:

```sh
sh scripts/setup.sh upgrade
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1 upgrade
```

`upgrade` backs up the store, tags the current app image as
`crewdash:rollback`, rebuilds (or pulls `--image`), re-renders, migrates, and
waits for health. If any of those fails it rolls back: re-tags the previous
image, re-renders with it, restores the pre-upgrade backup, and starts the
previous stack (exit 6, or 5 when the new stack was unhealthy). If the rollback
itself fails it exits 7; restore by hand from `<data home>/backups` (see
[OPERATIONS.md](OPERATIONS.md#upgrade-and-rollback)). Run without a checkout,
`upgrade` keeps the existing `crewdash:local` image.

## Uninstall

```sh
crewdash uninstall
crewdash uninstall --purge
crewdash uninstall --purge --yes
```

```powershell
crewdash.cmd uninstall -Purge -Yes
```

- `uninstall` stops and removes the services and keeps the data home and the
  named volumes, so `crewdash install` brings everything back.
- `uninstall --purge` starts the store, takes a backup, asks you to type `yes`,
  then removes the containers, the project's named volumes
  (`crewdash_clickhouse`, `crewdash_clickhouse_logs`, `crewdash_otelcol` for
  the default project), and the data home. The backups are moved aside first
  to `<data home>.backups-<timestamp>`. The answer can be typed at the
  terminal or piped in (`echo yes | crewdash uninstall --purge`), because the
  script's Docker calls do not read standard input.
- `--yes` (`-Yes`) skips the prompt for unattended use. It is valid only with
  `--purge`; on its own it is a usage error (exit 2).
- Any other answer aborts with exit 9 and removes nothing. If the purge
  started the store for its backup, an abort (or a failed backup) stops that
  store container again; a store that was already running is left running.
- Images stay in Docker's image store (`crewdash:local`, `crewdash:rollback`,
  or the `<project>:` tags, and the pinned collector, ClickHouse, and Python
  images); remove them with `docker image rm` if you no longer want them.
- Remove the plugin and any telemetry block you added to
  `~/.claude/settings.json`.
- The teardown scripts below do all of this in one run: the purge, the
  images, and the plugin.

### Removing everything: the teardown scripts

`uninstall --purge` leaves the images and the Claude Code plugin, and it needs
an intact data home. To take the machine back to how it was before `install`,
run the teardown script from the checkout: `scripts/teardown.sh` on macOS,
Linux, and WSL 2, or `scripts/teardown.ps1` in Windows PowerShell 5.1 or
PowerShell 7. The two are twins, like the setup scripts: the same options,
steps, order, and dry-run plan. Preview first; the preview runs only
read-only probes and changes nothing:

```sh
sh scripts/teardown.sh --dry-run
sh scripts/teardown.sh
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\teardown.ps1 -DryRun
powershell -ExecutionPolicy Bypass -File scripts\teardown.ps1
```

It lists what it found, asks you to type `yes` (`--yes` or `-Yes` skips the
prompt), and then removes, in this order:

1. the store, through the setup script's `uninstall --purge` (backup first),
   when the project's volumes exist; a failed purge stops the teardown with
   nothing else removed;
2. every container, network, and volume still labelled with the Compose
   project, which also covers an install whose data home is broken or gone;
3. the data home, after moving `backups/` to `<data home>.backups-<timestamp>`
   together with the audit public key (`keys/audit_ed25519.pub.pem`), so the
   kept archive copies stay verifiable (see
   [OPERATIONS.md](OPERATIONS.md#audit-verify)); the private key is not kept.
   A folder holding anything an install never writes is refused, so a wrong
   `--data-home` cannot delete your files;
4. the images: `crewdash:local`, `crewdash:rollback`, an app image pulled with
   `--image`, and the pinned collector, ClickHouse, and Python images once no
   other crew-dash install is left; an image a container still uses is kept,
   and the summary names it;
5. for the default project, the `crewdash-hooks` plugin and the `crew-dash`
   marketplace, through `claude plugin uninstall` and
   `claude plugin marketplace remove`.

A last check confirms each item is gone. The scripts edit no file they did
not create, so they list the rest for you: a telemetry block in
`~/.claude/settings.json`, a shell-profile line (and on Windows, a PowerShell
profile line or a user `Path` entry) that puts `<data home>/bin` on `PATH`, a
running `crewdash notify`, the test images (`crewdash-test:local`), and any
other crew-dash install they find. Run again, a teardown finds nothing and
exits 0.

| Option (`teardown.sh`) | `teardown.ps1` | Meaning |
|---|---|---|
| `--data-home <dir>` | `-DataHome <dir>` | data home (default `$CREWDASH_HOME`, else `~/.crewdash`) |
| `--project <name>` | `-Project <name>` | Compose project (default: the data home's, else `crewdash`); remove a drill with its own `--project` and `--data-home` |
| `--no-backup` | `-NoBackup` | skip the store backup, for a store that cannot start or volumes whose data home is gone; without it the script refuses those (exit 3) |
| `--keep-images` | `-KeepImages` | leave every image in place |
| `--keep-plugin` | `-KeepPlugin` | leave the plugin and the marketplace in place |
| `--yes` | `-Yes` | skip the typed `yes` |
| `--dry-run` | `-DryRun` | print the plan; change nothing |
| `-h`, `--help` | `-Help` | print the usage text |

| Code | Meaning |
|---|---|
| 0 | removed, or nothing to remove; a rerun is safe |
| 1 | a step failed; the message lists what remains |
| 2 | usage error (unknown option, or the home folder as data home) |
| 3 | refused: store volumes it cannot back up, or a data-home folder holding files an install never writes |
| 4 | Docker is unreachable |
| 9 | aborted: the prompt was not answered `yes` |

**For scripts and agents.** Run the dry run first and show its plan to whoever
asked for the teardown. Pass `--yes`, `--no-backup`, `--keep-images`, or
`--keep-plugin` (`-Yes`, `-NoBackup`, `-KeepImages`, `-KeepPlugin`) only when
that person asked for them. Exit 3 is a refusal that protects data: report
its message instead of retrying with `--no-backup`. The machine-readable
surface (both spellings of every option, the steps, the exit codes) is
`teardown` in `contracts/cli.yaml`.

## Troubleshooting by preflight message

Every message starts with `crewdash:`. The exit code tells you the class.

| Message | Exit | Fix |
|---|---|---|
| `the docker command was not found` | 4 | Install Docker Desktop and start it; on Linux, Docker Engine with the Compose plugin. |
| `Docker is not reachable` | 4 | macOS and Windows: start Docker Desktop and wait for the engine. Linux: `sudo systemctl start docker`, and join the `docker` group. WSL: use the WSL 2 based engine and turn on WSL integration for the distribution. |
| `Docker Compose v2 is missing` | 4 | Linux: install `docker-compose-plugin`. Docker Desktop: update it; it ships Compose v2. |
| `Docker Compose <version> is older than 2.24.0; update Docker (Desktop) or the Compose plugin` | 4 | Update Docker Desktop or the Compose plugin. |
| `on Windows, run scripts/setup.ps1 in PowerShell (Docker Desktop with the WSL 2 based engine)` | 3 | `setup.sh` was started from a Windows shell (Git Bash, MSYS, Cygwin); use `setup.ps1`, or run `setup.sh` inside WSL 2. |
| `Docker runs <os> containers; switch Docker Desktop to Linux containers (the WSL 2 based engine on Windows)` | 3 | Switch Docker Desktop to Linux containers. |
| `unsupported Docker architecture <arch> (amd64 or arm64)` | 3 | Use an amd64 or arm64 engine. |
| `Docker reports <n> bytes of memory; give Docker Desktop at least <floor> bytes in Settings > Resources > Memory` | 3 | Raise Docker Desktop's memory. `<floor>` is 4294967296 (4 GiB) unless `CREWDASH_MIN_MEMORY_BYTES` sets another. On Linux the message says crew-dash needs at least that many bytes free for its containers. |
| `workspace <dir> does not exist (Docker would create it as an empty folder); fix the path in --workspace` | 3 | Correct the `--workspace` path. |
| `transcripts directory <dir> does not exist; fix --transcripts` | 3 | Correct the `--transcripts` path. |
| `port <n> on 127.0.0.1 is in use: stop what uses it or pick another with --ports ui=,api=,otlp_grpc=,otlp_http= (the intake port 8503 is fixed for the crewdash project)` | 3 | Stop the other program, or move the UI, API, or OTLP port. Port 8503 cannot move for the default project. When the project is already running, the ports it publishes itself are skipped and every other port is still probed, so a port you changed with `--ports` that something else holds stops here rather than at start-up. |
| `--ports: the intake port is fixed at 8503 for the crewdash project (the hook URL takes no variables); only a --project drill may move it` | 2 | Leave the intake port alone, or use another `--project` for a drill. |
| `Docker cannot mount <path> read-only for the services` | 3 | macOS: share the folder (Settings > Resources > File sharing). WSL: keep it inside the distribution or on a shared drive. Linux: make it readable by your UID. Windows: keep it on a local drive Docker Desktop can share. |
| `cannot pull <image> (check the network or proxy)` | 3 | Check the network or proxy, or use `--offline` with the image already present. |
| `--offline needs the pinned wheels in <repo>/.wheels/<arch>/` | 3 | Provide the wheels, or install online. |
| `--offline: the base image <image> is not present; run install online once or docker load it` | 3 | Install online once, or `docker load` the image. |
| `the in-container checks failed (see above)` | 3 | Read the check lines above it: `data_home_writable` (make the data home owned by the user who runs crewdash), `data_home_free` (free space or pass `--data-home`), `docker_free` (free space for Docker's images and volumes: Docker Desktop's disk usage limit, or Docker Engine's data-root file system). |
| `warning: Podman is untested; Docker Engine or Docker Desktop is supported.` | none | Use Docker Engine or Docker Desktop. |
| `warning: rootless Docker is untested.` | none | Use rootful Docker if the install fails. |
| `refusing data home <dir>` | 2 | The data home cannot be `/` or your home folder itself. |
| `--yes confirms uninstall --purge and goes with it` | 2 | Use `--yes` only together with `uninstall --purge` (`-Yes` with `-Purge` on Windows). |
| `aborted; nothing was removed` | 9 | The purge confirmation was not `yes`; run it again and type `yes`, or add `--yes`. |
| `crew-dash is not installed in <dir> (run install, or pass --data-home)` | 8 | Install first, or point at the right data home. |
| `crew-dash is not installed in <dir> (no crewdash.yaml)` | 8 | `run open` and `run close` read the workspace roots from the data home's settings to name the project and decide whether to mirror the ledger; install first, or pass `--data-home`. |
| `run <slug>/<id> is closed (<ledger> holds a run_end line); omit --run to join or open another run` | 3 | `claude --workflow --run` named a finished run; leave out `--run`, or name a new id. |
| `run already open: <ledger> holds a run_start line (close it with: crewdash run close <slug> <id>, or pick another id)` | 3 | Close the run, or open another id. |
| `run already closed: <ledger> holds a run_end line` | 3 | The run is finished; open a new one. |
| `no ledger at <ledger> (open the run first: crewdash run open <slug> <id>)` | 3 | Open the run before closing it, or check the slug and id. |
| `run folder <dir> does not exist (open the run first: crewdash run open <slug> [<id>])` | 3 | Give `--run-dir` the run folder `crewdash run open` created. |
| `cannot read a session tag from /dev/urandom` | 1 | `crewdash claude` needs `/dev/urandom` and `od`; there is no weaker fallback. |
| `the app image build failed (see the build output above)` | 1 | Read the build output; for a network failure, retry or use `--offline`. |
| `services were not healthy in time; see: crewdash status, crewdash logs <service>` | 5 | Find the unhealthy service with `crewdash status` and read its logs. |
| `the store migration failed; see: crewdash logs migrate` | 6 | Read `crewdash logs migrate`. |
| `claude is not on PATH (install Claude Code first)` | 1 | Install Claude Code. |
| `notify needs curl on the host` | 1 | Install `curl`. |

## Organization policies that stop collection

Two managed-settings policies can stop collection even when crew-dash is
healthy:

- **Session-only plugin loading turned off.** Managed settings can block
  marketplaces and turn off session-only plugin loading. `crewdash claude`
  loads the hook plugin with `--plugin-dir`, so under that policy its sessions
  still export OpenTelemetry but send no hook events (no live start and stop
  state, no sub-agent lineage from hooks). Use the every-session mode with the
  plugin installed from an allowed marketplace, or ask your administrator. The
  policy's setting name is not recorded here (unverified).
- **An `allowedHttpHookUrls` list without the intake URL.** If managed settings
  set `allowedHttpHookUrls`, it must include `http://127.0.0.1:8503/*`;
  otherwise the plugin's HTTP hooks cannot reach the intake.

`crewdash doctor` cannot see either policy; it checks that the data home's
plugin copy posts to the right URL, not what Claude Code allows.
