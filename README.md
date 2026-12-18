# crew-dash

crew-dash is a local, self-contained monitoring pipeline for AI agent
activity: it collects Claude Code sessions and their sub-agents (OpenTelemetry
metrics, events, and traces; hook events; transcript metadata), Clubhouse-style
run ledgers and run records, and any agent framework that exports OTLP; stores
them in ClickHouse; runs anomaly detections; and shows what is running now,
statistics across workflows, drill-down from workflow to run to step to
session, anomalies, and the pipeline's own health.

- **One prerequisite.** Docker with Compose v2 on macOS, Linux, or Windows
  (WSL 2 based engine), amd64 or arm64. Every service is a Linux container;
  nothing else is installed on the host. A machine that only runs Claude Code
  sessions, such as a container on the stack's Docker host, needs no Docker:
  `install --client <host>` sets it up as a client
  ([client-only install](docs/INSTALL.md#a-client-only-install-no-docker)).
- **Local only.** Every port is published on `127.0.0.1`. No component phones
  home.
- **No content by default.** Prompts, tool arguments and output, and messages
  are stored only as SHA-256 hashes and sizes unless you turn on a named
  switch.
- **Tamper-evident.** A hash-chained, Ed25519-signed audit archive you can
  verify offline.

## Quickstart

macOS, Linux, or WSL 2 (Windows PowerShell users: see
[docs/INSTALL.md](docs/INSTALL.md#install)):

```sh
git clone https://github.com/GSA/crewdash.git
cd crew-dash
sh scripts/setup.sh install
export PATH="$HOME/.crewdash/bin:$PATH"
crewdash status
# then, from any project folder:
crewdash claude --workflow <slug>
```

Claude Code in a container on the same Docker host? Install the client there
instead: `sh scripts/setup.sh install --client host.docker.internal`
([details](docs/INSTALL.md#a-client-only-install-no-docker)).

Open the dashboard at <http://127.0.0.1:8501/>. `crewdash claude` starts
Claude Code with telemetry, the hook plugin, and a session tag for that
session; `--workflow <slug>` also opens a tracked run of that workflow in the
current folder (or joins its open run) and attributes the session to it
([declared runs](docs/INSTALL.md#declared-runs-crewdash-run-open-and-crewdash-run-close)).
On Windows the same command is `crewdash.cmd claude -Workflow <slug>`
([the PowerShell launcher](docs/INSTALL.md#per-session-default-crewdash-claude)).
Start every session of that workflow the same way (a resumed session joins
the open run), let the agent log steps with `crewdash runlog event`, and
close the run with `crewdash run close <slug> <id>`; the hook plugin's skill
tells the agent how. [Tracking a workflow run, step by
step](docs/INSTALL.md#tracking-a-workflow-run-step-by-step) lists what is and
is not tracked. Projects whose workflows write their own
`runs/<workflow>/<run-id>/` ledgers and `data/run.json` records are read in
place when you name their parent folder at install with `--workspace <dir>`
(repeatable).
To collect every session instead, see
[collection modes](docs/INSTALL.md#collection-modes).

To install the hook plugin for every session from inside Claude Code:

```text
/plugin install crewdash-hooks --marketplace GSA/crewdash
```

The repository is a plugin marketplace named `crew-dash` carrying the
`crewdash-hooks` plugin. `claude plugin validate` looks for the line above;
the documented form of the same install uses the `plugin@marketplace` ID:
`/plugin marketplace add GSA/crewdash`, then
`/plugin install crewdash-hooks@crew-dash`, or from a shell
`claude plugin marketplace add GSA/crewdash` and
`claude plugin install crewdash-hooks@crew-dash`. Whether the `--marketplace`
form above works in a session is unverified
([details](docs/INSTALL.md#installing-the-hook-plugin)).

## Dashboard pages

Seven Streamlit pages at <http://127.0.0.1:8501/>. Live panels refresh every
2 s; the Overview's statistics and workflow list every 30 s. Every tile and
column carries a hover definition, and tables open their rows through an
`Open ↗` column.

- **Overview**: what is running now (workflows, runs, sessions, agents),
  today's totals, the running runs and active sessions, 30-day statistics,
  and every workflow seen.
- **Workflow**: one workflow's recent runs and its trends across runs
  (duration, tokens, cost), each chart with a table twin.
- **Run**: one run's live status strip, its dashboard-template panels, the
  declared and observed step graphs, the step timeline, and efficiency.
- **Step**: one step's live status and its agent and tool timeline, with the
  sessions that did the work.
- **Session**: one Claude Code session's agent tree, lineage table, and tool
  calls, with a search box and a tool filter.
- **Anomalies**: the detections as a worklist: severity chips with counts,
  one table, a card with evidence links and an Acknowledge button for the
  selected row, and "Acknowledge all shown".
- **Health**: the pipeline's own status, the canary lag, validation
  failures, free disk, the last audit seal, every health check, and the
  services graph.


The tmux session watcher is optional: `sh scripts/setup.sh install --with-watcher`
copies it into the data home. `sh scripts/install_tools.sh --check` checks for
tmux and Python, and the same script installs them when they are missing.
See [the watcher](docs/INSTALL.md#optional-tmux-session-watcher).

## Uninstall

`crewdash uninstall` stops the stack and keeps its data;
`crewdash uninstall --purge` also deletes the data, after a backup. To remove
everything an install put on the machine (the store after a backup, the data
home, the images, and the hook plugin), preview and then run the teardown
script from the checkout. It asks you to type `yes`, keeps the backups beside
the old data home, and lists anything it leaves for you to remove:

```sh
sh scripts/teardown.sh --dry-run
sh scripts/teardown.sh
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\teardown.ps1 -DryRun
powershell -ExecutionPolicy Bypass -File scripts\teardown.ps1
```

Options and exit codes:
[removing everything](docs/INSTALL.md#removing-everything-the-teardown-scripts).

## Documentation

| Document | What it covers |
|---|---|
| [docs/INSTALL.md](docs/INSTALL.md) | prerequisites per platform, the setup scripts and the `crewdash` command, ports, reaching the stack from another container and the client-only install, collection modes, the plugin, upgrade, uninstall, removing everything with the teardown scripts, troubleshooting |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | up and down, status, logs, `doctor`, backup, restore, retention, audit verify, upgrade and rollback |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | components, data flow, identity and lineage, retention, the near-real-time path, portability |
| [docs/SECURITY.md](docs/SECURITY.md) | threat model, network exposure, container hardening, database users, content switches, the audit chain, what is never stored |
| [docs/DETECTIONS.md](docs/DETECTIONS.md) | every detection rule, the tiers, the alert budget and digest |
| [docs/INSTRUMENTING.md](docs/INSTRUMENTING.md) | Claude Code, the Agent SDK, OpenLLMetry and OpenInference, the OTTL mapping |
| [docs/telemetry_clause.md](docs/telemetry_clause.md) | the block a workflow prompt pastes in so its runs are attributed |

## Repository layout

| Path | Contents |
|---|---|
| `scripts/` | the only host code: `setup.sh` and `setup.ps1` (install and operate), `teardown.sh` and `teardown.ps1` (remove an install) |
| `docker/` | the app image, the Compose files, pinned image digests |
| `config/` | collector, ClickHouse, Streamlit, and example settings |
| `contracts/` | DDL, the API, field classes, the OTTL mapping, schemas |
| `detections/` | the detection rules |
| `plugins/`, `.claude-plugin/` | the hook plugin and its marketplace |
| `src/crewdash/` | the services (ingest, intake, audit, detect, API, UI, admin) |
| `docs/` | the documentation listed above |

crew-dash holds the pipeline only, never the data its users gather: runtime
data lives in the data home (`~/.crewdash` by default), outside the
repository.

## For coding agents

- The command surface is machine-readable: `contracts/cli.yaml` lists every
  command and option of the setup scripts (`crewdash`) and the teardown
  scripts (`teardown`), in both the sh and the PowerShell spelling, with their
  steps and exit codes.
- Lifecycle commands change the user's machine. Run the dry run first
  (`--dry-run`, `-DryRun`) and show the plan; get the user's go-ahead before
  `uninstall --purge` or a teardown, and pass `--yes`, `--no-backup`, or
  `--keep-images`/`--keep-plugin` only when the user asked for them. A
  teardown's exit 3 is a refusal that protects data: report it, do not retry
  with `--no-backup`.
- Each sh script has a PowerShell twin with the same options, steps, order,
  and plan; they are kept in step. One exception: the client-only install
  (`install --client`, `--spool`) is in `setup.sh` only.

## License

See [LICENSE](LICENSE).
