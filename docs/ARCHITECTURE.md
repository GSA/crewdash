# Architecture

crew-dash is a self-contained monitoring pipeline for AI agent activity:
collect, store, detect, display. The whole server side runs as Linux
containers in one Docker Compose project, `crewdash` (another name with
`--project`, for drills next to a live install), on the user's machine
(Docker Desktop's Linux VM on macOS and Windows, Docker Engine directly on
Linux). On the host there is only the setup script, installed as the
`crewdash` command, and the hook plugin's configuration, which Claude Code
reads; the hooks themselves post to a container. The command's run commands
(`run open`, `run close`, `runlog event`, `claude --workflow`) write ledger
lines under the project folder and, in the data home, the session's claim
and a mirrored ledger; nothing else on the host writes data.

## System at a glance

The next four charts show the same system from different angles. Names in the
boxes are the Compose service names used in the [Components](#components)
table, so each box can be looked up there. Ports are the defaults; a drill
project can publish others (`CREWDASH_PORT_*`), except the intake's container
port, which stays 8503.

| Mark | Meaning |
|---|---|
| Solid arrow | a network call or a direct write; the arrow points the way the data moves |
| Dashed arrow | a read of files through a read-only mount, or a poll |
| Cylinder | stored data: database tables or files on disk |
| Blue box | a service that publishes a port on `127.0.0.1` |
| Yellow box | a service on the internal backend network only |
| Dashed outline | a one-shot container: it runs, then exits |
| Grey box | a program or file on the host |

### Network view: who talks to whom

Agents on the host send OpenTelemetry to the `collector` and hook posts to the
`intake`. Those two, plus the `api` and the `ui`, are the only containers that
publish a port, and every port is bound to `127.0.0.1`. Everything that touches
ClickHouse sits on the `backend` network, which Compose marks `internal`, so no
container on it has a route out of Docker.

```mermaid
flowchart LR
    accTitle: crew-dash network view
    accDescr: Agents on the host send OpenTelemetry to the collector and hook posts to the intake. The collector, intake, api, and ui publish ports on 127.0.0.1. Every service that reads or writes ClickHouse is on the internal backend network, and ClickHouse publishes no port.

    classDef host fill:#f6f8fa,stroke:#57606a,color:#1f2328
    classDef pub fill:#ddf4ff,stroke:#0969da,color:#1f2328
    classDef back fill:#fff8c5,stroke:#9a6700,color:#1f2328
    classDef oneshot fill:#fff8c5,stroke:#9a6700,color:#1f2328,stroke-dasharray:4 3
    classDef store fill:#dafbe1,stroke:#1a7f37,color:#1f2328

    %% Host side: the agents, the setup script, and what shows the results.
    subgraph HOST["Host: macOS, Linux, or Windows"]
        CC["Claude Code session"]
        HP["crewdash-hooks plugin<br/>loaded inside Claude Code"]
        OF["Other-framework agents<br/>OpenLLMetry, OpenInference"]
        CLI["crewdash command<br/>setup.sh or setup.ps1"]
        BR["Browser"]
        NOTIFY["crewdash notify<br/>optional, uses curl"]
    end

    subgraph COMPOSE["Docker Compose project crewdash"]
        %% These four are on both networks; their ports reach the host.
        subgraph PUB["Published on 127.0.0.1 (edge and backend networks)"]
            COL["collector<br/>otelcol-contrib<br/>4317 gRPC, 4318 HTTP"]
            INT["intake<br/>8503"]
            API["api<br/>8502"]
            UI["ui<br/>8501"]
        end
        %% The backend network is internal: nothing here can reach the internet.
        subgraph BACK["Backend network only (internal)"]
            CH[("clickhouse<br/>no published port")]
            ING["ingest"]
            SEAL["sealer"]
            DET["detect"]
            MIG["migrate<br/>one-shot"]
            ADM["admin<br/>one-shot, admin profile"]
        end
    end

    %% Telemetry in.
    CC -->|"OTLP: metrics, log events, traces"| COL
    OF -->|"OTLP gRPC or HTTP"| COL
    CC -.->|"loads"| HP
    HP -->|"HTTP POST /v1/hooks"| INT

    %% Into and out of the store.
    COL -->|"ClickHouse exporter<br/>persistent queue"| CH
    ING -->|"insert batches<br/>derived tables"| CH
    DET -->|"read data<br/>write detections"| CH
    API -->|"queries"| CH
    UI -->|"queries, live fragments"| CH
    SEAL -->|"weekly store backup"| CH
    MIG -->|"forward-only DDL,<br/>rollup views, TTLs"| CH
    ADM -->|"doctor, backup, restore"| CH

    %% Out to people.
    BR -->|"HTTP 8501"| UI
    NOTIFY -->|"server-sent events<br/>/v1/stream"| API
    CLI -->|"docker build,<br/>compose up and down"| COMPOSE
    CLI -->|"render, secrets, doctor,<br/>backup, restore, audit verify"| ADM

    class CC,HP,OF,CLI,BR,NOTIFY host
    class COL,INT,API,UI pub
    class ING,SEAL,DET back
    class MIG,ADM oneshot
    class CH store
```

In words:

- OTLP from Claude Code and from other frameworks goes to `collector` on 4317
  (gRPC) or 4318 (HTTP). The plugin's hook posts go to `intake` on 8503.
- `collector` writes ClickHouse itself. `intake` never touches the store: it
  only appends spool files (see the next chart).
- `ingest`, `detect`, `api`, `ui`, `sealer`, `migrate`, and `admin` reach
  ClickHouse over the `backend` network. ClickHouse publishes nothing.
- `ui` and `api` are the read side. A browser opens `ui`; `crewdash notify`
  follows `api`'s event stream.
- The `crewdash` command is the only code on the host. It builds and starts the
  project, and runs the one-shot `admin` tasks.

### File view: spools, mounts, and who may write

Services hand data to each other through files in the data home before it
reaches the store, and `ingest` also reads the user's own files. Every read of
a user file is through a read-only bind mount.

```mermaid
flowchart LR
    accTitle: crew-dash file and mount view
    accDescr: Intake and the collector append spool files in the data home, and the crewdash run commands on the host write run claims and mirrored ledgers there. Ingest reads the spools, the claims, the mirrored ledgers, the workspace run folders, and the Claude Code transcripts, all read-only, and writes only its watermarks. Intake also writes the runs that client installs upload with a client token, which ingest reads like mirrored ledgers. The sealer reads the spools and the signing key read-only and writes the audit archive and the backups.

    classDef host fill:#f6f8fa,stroke:#57606a,color:#1f2328
    classDef pub fill:#ddf4ff,stroke:#0969da,color:#1f2328
    classDef back fill:#fff8c5,stroke:#9a6700,color:#1f2328
    classDef store fill:#dafbe1,stroke:#1a7f37,color:#1f2328

    %% Left: who writes the spools. The user's own files are only ever read.
    subgraph WRITERS["Writers"]
        INT["intake"]
        COL["collector"]
        RUNOPEN["crewdash run open, run close,<br/>runlog event, claude --workflow<br/>run on the host"]
    end

    %% Middle: the hand-off files in the data home (default ~/.crewdash).
    subgraph SPOOL["Data home: spool"]
        SH[("spool/hooks<br/>one file per UTC day")]
        SO[("spool/otlp<br/>redacted OTLP")]
        SC[("spool/claims<br/>one file per session tag")]
        SR[("spool/runs<br/>mirrored ledgers of project<br/>folders under no root")]
        SU[("spool/uploads<br/>runs and claims uploaded<br/>by client installs")]
    end

    %% The user's own files, mounted read-only into ingest alone.
    subgraph USER["User files on the host"]
        WS[("Workspace roots<br/>runs/*/events.jsonl<br/>data/run.json")]
        TR[("~/.claude/projects<br/>transcripts")]
    end

    %% Right: the readers and what they are allowed to write.
    subgraph READERS["Readers"]
        ING["ingest"]
        SEAL["sealer"]
    end

    subgraph STATE["Data home: state and archive"]
        WM[("watermarks")]
        KEYS[("keys<br/>audit signing key")]
        AUD[("audit<br/>hash chain, signed")]
        BK[("backups")]
    end

    INT -->|"append"| SH
    COL -->|"append"| SO
    RUNOPEN -->|"write a claim"| SC
    RUNOPEN -->|"mirror the ledger"| SR
    INT -->|"client uploads<br/>(token scope)"| SU

    SH -.->|"read-only<br/>poll 1 s"| ING
    SO -.->|"read-only, poll 2 s<br/>trace lineage only"| ING
    SC -.->|"read-only<br/>every refresh"| ING
    SR -.->|"read-only, poll 2 s<br/>as one more root"| ING
    SU -.->|"read-only, poll 2 s<br/>as one more root"| ING
    WS -.->|"read-only, poll 2 s<br/>new runs every 10 s"| ING
    TR -.->|"read-only, poll 2 s<br/>new files every 10 s"| ING
    ING -->|"read-write"| WM

    SH -.->|"read-only"| SEAL
    SO -.->|"read-only"| SEAL
    KEYS -.->|"read-only"| SEAL
    SEAL -->|"daily segments"| AUD
    SEAL -->|"weekly store backup,<br/>daily archive copy"| BK

    class WS,TR,RUNOPEN host
    class INT,COL pub
    class ING,SEAL back
    class SH,SO,SC,SR,SU,WM,KEYS,AUD,BK store
```

In words:

- Two services write spools: `intake` (hook lines, and the runs client
  installs upload with a client token, in `spool/uploads`) and `collector`
  (redacted OTLP). The host's run commands (`crewdash run open`, `run close`,
  `runlog event`, and `claude --workflow`) write the run claims
  (`spool/claims`) and, for a project folder under no workspace root, the
  mirrored ledgers (`spool/runs`). Nothing else writes under `spool`.
- `intake` mounts only `spool/hooks` and `spool/uploads` read-write, and
  `tokens` (the client tokens' digests) read-only. Upload paths come from the
  token's scope, never from the client
  ([SECURITY.md](SECURITY.md)).
- `ingest` mounts the whole `spool` folder read-only, so it also sees the run
  claims and the mirrored ledgers the host commands write. Its transcripts
  and workspace mounts are read-only too, and it is the only service that
  has them.
- Because `ingest` and `sealer` mount `spool` read-only, neither prunes it, and
  nothing else does: the intake's spool folders are never pruned.
- `sealer` signs with the key in `keys` and never writes it.
- `admin` (not drawn) mounts the whole data home read-write, which is why it
  runs only on demand.

### Data flow: from source to screen

Every source ends up in ClickHouse, then in the derived tables, then on a
screen or in an alert. The numbered paths in [Data flow](#data-flow) below
describe each hop in detail; the labels here give the polling intervals.

```mermaid
flowchart LR
    accTitle: crew-dash data flow from source to screen
    accDescr: OTLP goes through the collector pipeline into ClickHouse and the OTLP spool. Hook events go through the intake into the hook spool. Ingest polls the spools, the ledgers, the run records, the transcripts, and the claims, and writes the event tables and the derived session and run tables. Detect reads the store and writes detections. The api and the ui read the store; the sealer archives the spools.

    classDef host fill:#f6f8fa,stroke:#57606a,color:#1f2328
    classDef pub fill:#ddf4ff,stroke:#0969da,color:#1f2328
    classDef back fill:#fff8c5,stroke:#9a6700,color:#1f2328
    classDef store fill:#dafbe1,stroke:#1a7f37,color:#1f2328

    subgraph SRC["Sources"]
        S1["Claude Code OpenTelemetry<br/>metrics, log events, traces"]
        S2["Other frameworks<br/>OTLP"]
        S3["Hook events<br/>crewdash-hooks plugin"]
        S4["Run ledgers and run records<br/>workspace roots and spool/runs"]
        S5["Transcript metadata"]
        S6["Run claims"]
    end

    %% Path 1: OTLP. The processor order is in the next chart.
    COL["collector pipeline<br/>redact, normalize, batch 1 s"]
    %% Path 2: hooks.
    INT["intake<br/>screen, hash content in memory,<br/>append one line per hook"]
    SPO[("spool/otlp")]
    SPH[("spool/hooks")]

    %% Path 3: files, polled with watermarks.
    ING["ingest<br/>watermarks, deterministic event_id,<br/>lineage, session and run attribution"]

    subgraph STORE["ClickHouse"]
        OT[("otel_logs, otel_traces,<br/>otel_metrics_*")]
        EV[("hook_events, ledger_events,<br/>run_records, transcript_meta")]
        DER[("sessions, runs_index,<br/>agent_links, rollups")]
        DETS[("detections")]
    end

    DET["detect<br/>Tier 1 per batch<br/>Tiers 2 and 3 on schedule"]
    SEAL["sealer"]
    AUD[("audit archive<br/>hash chain, Ed25519")]
    UI["ui<br/>re-queries every 2 s"]
    API["api<br/>REST and server-sent events"]
    NOTIFY["crewdash notify<br/>desktop notification"]
    BR["Browser"]

    S1 -->|"OTLP"| COL
    S2 -->|"OTLP"| COL
    COL -->|"ClickHouse exporter"| OT
    COL -->|"file exporter"| SPO
    S3 -->|"HTTP POST 8503"| INT
    INT --> SPH

    SPH -.->|"poll 1 s"| ING
    SPO -.->|"poll 2 s"| ING
    S4 -.->|"poll 2 s"| ING
    S5 -.->|"poll 2 s"| ING
    S6 -.->|"every refresh"| ING
    ING -->|"insert"| EV
    ING -->|"rebuild touched keys<br/>every 5 s"| DER

    SPH -.-> SEAL
    SPO -.-> SEAL
    SEAL --> AUD

    OT --> DET
    EV --> DET
    DER --> DET
    DET -->|"write"| DETS

    STORE --> UI
    STORE --> API
    UI --> BR
    API -->|"server-sent events"| NOTIFY

    class S1,S2,S3,S4,S5,S6,NOTIFY,BR host
    class COL,INT,UI,API pub
    class ING,SEAL,DET back
    class OT,EV,DER,DETS,SPO,SPH,AUD store
```

In words:

- **OTLP** passes through the collector pipeline and is written twice: to
  ClickHouse, and to the redacted OTLP spool that `ingest` reads for trace
  lineage and `sealer` archives.
- **Hooks** pass through `intake`, which replaces content with a SHA-256 and a
  length before anything is written, and land in the hook spool.
- **Client uploads** (run ledgers and claims from a client install with a
  token) pass through `intake`, which checks each ledger line against
  `contracts/event.schema.json` and appends it under `spool/uploads`.
- **Files** (ledgers, run records, transcripts, claims, and the two spools) are
  polled by `ingest`, which keeps a byte-offset watermark per file so a restart
  loses nothing and a replay stores nothing twice.
- **Derived tables** (`sessions`, `runs_index`, `agent_links`, and the rollups)
  are rebuilt for the keys a batch touched.
- **Detection** reads the store; **display** reads the store and the
  detections. The end-to-end target is p95 within 15 s (see
  [Near-real-time path](#near-real-time-path)).

### The collector pipeline

The OTLP receiver feeds one pipeline, in this order, for traces, metrics, and
logs. The configuration is `config/otelcol.yaml`, rendered from
`contracts/otel_mapping.yaml` ([INSTRUMENTING.md](INSTRUMENTING.md#the-ottl-mapping)
has the statements).

```mermaid
flowchart LR
    accTitle: OpenTelemetry collector pipeline
    accDescr: The OTLP receiver feeds the memory limiter, the redaction transform, the normalizing transform, the content-off transform, and a one second batch. The batch is exported to ClickHouse through a persistent queue and to the OTLP spool through the file exporter.

    classDef pub fill:#ddf4ff,stroke:#0969da,color:#1f2328
    classDef defense fill:#ffebe9,stroke:#cf222e,color:#1f2328
    classDef store fill:#dafbe1,stroke:#1a7f37,color:#1f2328

    R["otlp receiver<br/>4317 gRPC, 4318 HTTP"]
    ML["memory_limiter"]
    RD["transform/redaction<br/>hash user.email, delete content attributes<br/>removed when content.otel is true"]
    TF["transform<br/>add gen_ai.* and crew.* names,<br/>write sha256 and bytes twins,<br/>keep raw attributes"]
    CO["transform/content_off<br/>delete content attributes again<br/>removed when content.otel is true"]
    B["batch<br/>1 s"]
    CHX["clickhouse exporter<br/>persistent queue in the<br/>crewdash_otelcol volume"]
    FX["file exporter"]
    CHT[("ClickHouse otel_* tables")]
    SPO[("spool/otlp")]

    R --> ML --> RD --> TF --> CO --> B
    B --> CHX --> CHT
    B --> FX --> SPO

    class R,ML,TF,B,CHX,FX pub
    class RD,CO defense
    class CHT,SPO store
```

The two red-outlined boxes are the content defenses. When `content.otel` is
`true` in `crewdash.yaml`, the admin render step removes `transform/redaction`
and `transform/content_off` from the pipelines and changes nothing else;
`user.email` is still hashed.

## Components

| Component | Image and version | Role | Network, ports |
|---|---|---|---|
| `collector` | `otel/opentelemetry-collector-contrib:0.162.0`, pinned by digest [1], [2] | receives OTLP from Claude Code and other frameworks; redacts, normalizes, batches; writes ClickHouse and the OTLP spool | `edge` and `backend`; 4317, 4318 |
| `intake` | app image | receives the plugin's hook posts, hashes content in memory, appends one spool line per hook; with a client token registered, accepts run ledgers and claims uploaded by client installs into `spool/uploads` | `edge` and `backend`; 8503 (fixed) |
| `clickhouse` | `clickhouse/clickhouse-server:26.8.24.9` (26.8 LTS), pinned by digest [3], [4] | the store: SQL, TTLs, materialized-view rollups, concurrent readers | `backend` only; nothing published |
| `migrate` | app image, one-shot | forward-only migrations from `contracts/ddl`, rollup views, retention TTLs | `backend` |
| `ingest` | app image | polls ledgers, run records, the spools, and transcripts; resolves lineage; derives `sessions` and `runs_index`; runs `backfill` as a one-shot with the same mounts | `backend` |
| `sealer` | app image | seals spool lines into the daily hash-chained, signed audit archive; runs the weekly store backup and the daily archive copy | `backend` |
| `detect` | app image | runs the detection tiers and the alert budget ([DETECTIONS.md](DETECTIONS.md)) | `backend` |
| `api` | app image, FastAPI with native server-sent events (0.135 or later) [5] | machine API: run.json-compatible documents, Mermaid sources, health, the event stream | `edge` and `backend`; 8502 |
| `ui` | app image, Streamlit 1.65 [6], [7] | the dashboard: overview, workflows, runs, steps, sessions, anomalies, health | `edge` and `backend`; 8501 |
| `admin` | app image, one-shot, `admin` profile | render, secrets, checks, doctor, backup, restore, audit verify, client-token | `backend`; the whole data home mounted |

The app image is one image built from `docker/Dockerfile` on
`python:3.12.15-slim-trixie` [8]; each app service runs it as
`crewdash-svc <service>`. ClickHouse runs as the installing user with its data
and logs in named volumes [9], and its configuration is YAML in
`config.d` and `users.d` [10]. The collector's ClickHouse exporter creates
the `otel_*` tables itself; logs and traces are beta in the exporter and
metrics alpha [11].

## Data flow

Sources, all read in place:

- **Claude Code native OpenTelemetry**: metrics, log events, and beta traces,
  switched on per process by environment variables that project settings
  cannot set [12], [13]. `crewdash claude` sets them per session; the
  operator can put them in user settings instead.
- **Hook events** from the `crewdash-hooks` plugin, which the repository's
  marketplace carries [14], [15]. HTTP hooks post each hook's JSON to
  the fixed `127.0.0.1:8503`, since a hook URL takes no variables (a
  client-only install writes its own plugin copy with the stack's host name
  instead, as `curl` command hooks, since Claude Code blocks HTTP hooks to a
  private address, [INSTALL.md](INSTALL.md#a-client-only-install-no-docker)); each has a
  short timeout because HTTP hooks run in the foreground. SessionStart accepts
  only command and MCP-tool hooks, so it posts through an asynchronous
  exec-form `curl` command hook [16]–[18]. A failed hook is
  a non-blocking error, so a session carries on when the stack is down
  [16].
- **Transcript metadata** from `~/.claude/projects`, mounted read-only into the
  `ingest` container alone: model, usage, timestamps, working folder, session
  and agent IDs, and tool-use names and IDs. Message content is stored only as
  its SHA-256 and byte length.
- **Run ledgers and run records**: `runs/<workflow>/<run-id>/events.jsonl` and
  `data/run.json` under each configured workspace root, mounted read-only, and
  the ledgers the host's `crewdash` run commands mirror into
  `<data home>/spool/runs/` for project folders under no root (read with the
  other spools; paths `spool/runs/...`).
- **Other frameworks** that export OTLP, through the same collector, for
  example with OpenLLMetry [19] or OpenInference [20]
  ([INSTRUMENTING.md](INSTRUMENTING.md)). Their records land in the
  `otel_*` tables; the session, run, and rollup views are built from Claude
  Code's names, so no other agent is broken out on the screens. Collecting
  opencode sessions is not built.

Paths through the pipeline:

1. **OTLP**: `memory_limiter`, then `transform/redaction` (hash `user.email`,
   delete every content-bearing attribute), `transform` (add normalized
   names), `transform/content_off`, and `batch` with a 1 s timeout. The
   exporters write ClickHouse, with a persistent at-least-once sending queue
   in the `crewdash_otelcol` volume [11], and the redacted OTLP spool in
   the data home. The OTTL functions used (`set`, `delete_key`, `keep_keys`,
   `SHA256`, `Len`, `Int`) are confirmed for the collector release [21].
2. **Hooks**: `intake` answers each post with an empty 200 at once, screens the
   content fields (instruction-shaped text, sensitive paths, settings paths,
   secret patterns), replaces them with SHA-256 and byte length in memory, and
   appends one line to `spool/hooks/<UTC date>.jsonl`.
3. **Files**: `ingest` polls every source with byte-offset watermarks: the
   hook spool every 1 s, ledgers and run records every 2 s, transcripts and the
   OTLP spool every 2 s, and new runs and transcripts every 10 s. File events
   do not cross Docker Desktop's VM boundary reliably, so it polls on every
   platform and one code path serves all of them. Each record gets a
   deterministic `event_id`, so re-ingesting is idempotent, and `run.json`
   rewrites and partial last lines are handled. Ingest reads the OTLP spool
   only for trace lineage; the collector stores OTLP itself.
4. **Derived tables**: after each stored batch, `ingest` rebuilds the
   `sessions` and `runs_index` rows of the keys it touched (every 5 s). A
   run's gate wait pairs the ledger's gate lines: each `gate_resolved` closes
   the open `gate_requested` with the same `detail.gate` label, latest open
   first, in any step; an unlabeled `gate_resolved` closes the latest open
   unlabeled request of its step; unresolved requests add nothing.
5. **Audit**: `sealer` reads the redacted spools and appends hash-chained,
   signed records to the archive.
6. **Detection**: `detect` runs Tier 1 when a hook, ledger, or run-record
   batch lands (an OTel batch at most every 30 s, and a heartbeat every
   60 s), Tier 2 on each rule's schedule, and Tier 3 when a step
   (`step_end`), sub-agent (SubagentStop), or session (SessionEnd) closes.
7. **Display**: `ui` re-queries every 2 s with live fragments; `api` pushes
   server-sent events from an `ingested_at` cursor with `Last-Event-ID`
   resume [5].

Normalized names: raw attributes are kept as received (`claude_code.*`, hook
fields, ledger fields). The collector's `transform` and the ingest service add
OpenTelemetry GenAI names (`gen_ai.conversation.id`, `gen_ai.agent.id`,
`gen_ai.agent.name`, `gen_ai.tool.name`, `gen_ai.tool.call.id`,
`gen_ai.request.model`, `gen_ai.usage.*`), pinned to commit
`6fd0d763a092db245a54104fc1124031eb3c51d2` of the GenAI conventions
repository, which has no tagged release and is at Development stability
[22], [23]. Claude Code sets no `gen_ai.usage.*` itself; input tokens
are the sum of input, cache-read, and cache-creation tokens, as its
documentation maps them [13]. A `crew.*` namespace carries
`crew.project`, `crew.workflow`, `crew.run.id`, `crew.step`, `crew.node`, and
`crew.source` (`otel`, `hook`, `ledger`, `runrecord`, `transcript`).

## Identity and lineage

A run is keyed by `(crew.project, crew.workflow, crew.run.id)`, because
workflow slugs can repeat across projects. `crew.project` is the
workspace-relative folder that holds `runs/`. A Claude Code session joins a run
by, in order:

1. a run it declared: `crewdash claude` gives every session a tag
   (`CREW_SESSION_TAG` in its environment, `crew.session.tag` in its OTel
   resource). `crewdash claude --workflow <slug>` opens the workflow's run
   in the current folder (or joins its newest open run) before `claude`
   starts, and `crewdash run open <slug> [<id>]` run by the agent inside
   the session inherits the tag and writes the run's `run_start` line;
   either writes a claim (`<data home>/spool/claims/<tag>.json`) naming the
   run, and ingest matches the claim to the session through the tag (added
   2026-10-17; the launcher form on 2026-10-21);
2. its launch resource attributes, set by `crewdash claude --run <id>
   --workflow <slug>` through `OTEL_RESOURCE_ATTRIBUTES` [12];
3. any working folder it reported (its hooks and transcript lines carry the
   folder of each event) under the project folder, with its time window
   overlapping the run's start and end; the most specific project wins, and
   among several runs of that project the one open at the session's last
   event, then the latest started (a session that goes on into a rerun
   belongs to the rerun; a run that was never closed loses to the run started
   after it);
4. otherwise it stays unattributed and is counted as such. When the resource
   step matches more than one run (the same run id in several projects), the
   session's folders narrow them; if that still leaves more than one, the
   resource step answers nothing and the folder step decides. (Amended
   2026-10-17: the folder step used only the session's first folder, so a
   session started at a repo root never joined the run of a project below
   it, and two runs of one project left it unattributed.)

Every sub-agent gets a parent (`parent_agent_id`, or the session's main agent),
the spawning tool call (`spawn_tool_use_id`) when known, and a `link_method`.
Ingest resolves the link in this order and stops at the first source that
answers:

1. `trace`: the beta trace's `parent_agent_id` on the sub-agent span, which
   nests under the parent's tool span [12].
2. `hook`: not available today. SubagentStart carries only `agent_id` and
   `agent_type`, and `tool_use_id` appears only on tool events [24]. The
   slot stays in the order in case a later release adds the field.
3. `transcript`: the sub-agent transcript's `agentId` and `parentSessionId`,
   with `parentLastUuid` placing the spawn in the parent's sequence. That
   header is an observation, not documented [25]; without it, no
   transcript link is made.
4. `inferred`: the parent's sub-agent tool call (`PreToolUse` of `Agent` or
   `Task`; the tool was renamed from `Task`, which still works as an alias
   [25]) nearest before `SubagentStart`, within 5 s. When two or more
   spawns from one parent fall in that window, the link is `ambiguous` and is
   never guessed.

Every sub-agent known from any source (a sub-agent transcript, SubagentStart,
SubagentStop, or a trace span) gets a lineage row: with no answering source it
is `ambiguous` with no parent until a stronger source upgrades it. A later,
stronger source upgrades an earlier link and never downgrades one.
Links live in `agent_links`, keyed by `(session_id, agent_id)`, so nested
sub-agents form a tree; sub-agents can nest up to three layers below the main
conversation by default [25].

## Retention

| Tier | Contents | Kept |
|---|---|---|
| Hot | `otel_logs`, `otel_traces`, `otel_metrics_*`, `hook_events`, `transcript_meta`, `pipeline_health` | 30 days (`retention.hot_days`; 90 if disk allows) |
| Ledger | `ledger_events`, `run_records`, `runs_index` | indefinite |
| Rollups | `agg_hourly` (per session, agent, workflow, model), `sessions`, `agent_links` | 400 days (`retention.rollup_hourly_days`) |
| Rollups | `agg_daily`, `agg_tool_daily` | indefinite |
| Detections | `detections` with evidence pointers, `detections_catalog` | indefinite |
| Audit archive | hash-chained, signed daily segments | indefinite |
| Backups | weekly store backups and daily archive copies, run by the sealer | the newest 8 of each (`retention.backups_keep`) |

The DDL writes the default TTLs, the collector's exporter applies its single
TTL to the tables it creates [11], and every migration brings each table's
TTL in line with `crewdash.yaml`. Claude Code deletes transcripts after
`cleanupPeriodDays` (30 days by default, per its settings schema), so the
transcript importer runs continuously and raising that setting is
recommended.

## Near-real-time path

| Hop | Mechanism | Target |
|---|---|---|
| Claude Code to collector | OTLP logs every 5 s (the default); metrics every 10 s, set by the launcher (the default is 60 s) [12] | none |
| Hook to intake to spool to store | HTTP hook to `intake`, which appends to the spool; ingest polls every 1 s | none |
| Ledger line to store | ingest polls every 2 s | none |
| Collector to store | batch timeout 1 s | none |
| Store to screen | UI fragments re-query every 2 s; the API pushes SSE deltas from an `ingested_at` cursor | none |
| End to end | a canary reading that ingest writes every 60 s, timestamped again when the API displays it | event or ledger line to screen at p95 within 15 s; metrics within 30 s |

The canary lives only in `pipeline_health`, so it is never counted as agent
activity; the **Health** page shows its store and screen lag against the
target.

## Audit archive

`sealer` appends each redacted spool line to the current UTC day's segment as a
canonical JSON record with a SHA-256 `hash` and the previous record's hash in
`prev`, so the chain runs across days. Each day's checkpoint is signed with
Ed25519 (`cryptography`); a closed day is compressed. Spool files are tracked
by device, inode, and a hash of their first bytes, so a rotated file is never
sealed twice. `crewdash audit verify` checks the archive offline with only the
public key. See [SECURITY.md](SECURITY.md#audit-hash-chain-and-signing-key).

## API, dashboard, and graphs

The API serves overview and statistics, workflows, runs (including a
`run.json`-compatible document per run, its ledger lines, steps, timelines,
efficiency figures, and sessions), sessions with their agent tree and tool
calls, detections with acknowledgement, the detection catalog, pipeline health,
and `/v1/stream` (server-sent events) [5]. The full contract is
`contracts/api.openapi.yaml`.

The API renders Mermaid flowcharts and the UI shows them: a run's declared
graph (its steps and sub-steps in order), its observed graph (the same nodes
colored by status, with durations, retries, and gate waits; undeclared nodes
drawn with a distinct shape and dashed edges), a session's agent tree, and the
Compose services with their health. Labels come from untrusted ledgers, so the
graph builder never puts data into Mermaid syntax: node IDs are generated,
labels are capped at 80 characters, every character with a meaning in Mermaid,
Markdown, or HTML (quotes, backticks, brackets, `< > # % & ; | \`) is replaced
by an inert look-alike, and no `init`, `click`, `classDef`, or style directive
is ever emitted from data. Look-alikes replaced `#<codepoint>;` entities on
2026-10-13, because Streamlit's Mermaid shows entities as literal text. Each
graph has alt text, a table twin, and a downloadable `.mmd` source.

The dashboard's pages are the overview, workflows, runs, steps, sessions,
anomalies, and health. Every stat tile and table column carries its
definition as hover help, from one mapping (`crewdash.ui.definitions`); each
tile group has a "Definitions" popover for the same text. A table whose rows
have a page opens them through an `Open` link column instead of a list of
links below the table, so a fact is shown once. A status is a badge (glyph,
word, and colour), never colour alone. Long run-record panels (all metrics,
breakdowns, charts over time, checks and logs) fold into expanders, and the
tool-call and findings tables have a search, a filter, or a selection with a
detail card rather than one card per row.

The UI uses Streamlit's built-in `st.mermaid_chart` [26]. Its installed
1.65.0 frontend bundle carries Mermaid 11.17.2, initializes it with
`securityLevel` strict, and shows each graph as an SVG image, so it needs no
CDN and runs no script. A standalone page would have to vendor Mermaid 12.1.0
(MIT) [27] and allow inline styles in its CSP, which is why the built-in
renderer is used. Usage statistics are off [28].

Alerting: `detect` writes `detections`, the UI shows them live, and the
optional `crewdash notify` follows the API's event stream with `curl` and
raises desktop notifications, because containers cannot reach the desktop's
notification service.

## Portability

Docker carries everything that can run in a container, so every platform runs
the same pinned Linux images and the host keeps only what starts them:

- One prerequisite everywhere: Docker with Compose v2. Docker Desktop on
  macOS; Docker Engine with the Compose plugin, or Docker Desktop, on Linux
  [29]; Docker Desktop with the WSL 2 based engine on Windows, which also
  gives `docker` inside a WSL distribution through WSL integration [30].
  No Python, `uv`, or other runtime is installed on the host.
- One setup script per shell: `scripts/setup.sh` (POSIX `sh`) and
  `scripts/setup.ps1` (PowerShell 5.1 and 7, ASCII only). They run `docker`
  commands and simple file operations only; every step that needs logic runs in
  the one-shot `admin` container, in Python, once for all platforms.
- One teardown script per shell: `scripts/teardown.sh` and
  `scripts/teardown.ps1` remove an install completely. They hand the store to
  the setup script's `uninstall --purge` (backup first), then remove what the
  purge leaves: anything still labelled with the Compose project, the data
  home, the images, and the hook plugin, through `docker`, `claude`, and file
  operations only. They stay in the checkout, not in the data home.
- Each pair implements the same steps in the same order. `--dry-run`
  (`-DryRun`) prints the plan, one command per line with host paths as
  placeholders, and both twins print the same plan for the same scenarios.
- Preflight goes through Docker wherever it can, so one check works on every
  OS: the engine's OS type, architecture, and memory from `docker info`; free
  ports by publishing each on `127.0.0.1` in a throwaway container (Docker's
  default would publish on every address [31]); bind-mount reachability by
  mounting each path read-only into one; free disk from inside a container.
  Binds use the long syntax, which errors on a missing host path instead of
  creating it [32].
- What differs per platform is confined to the scripts: the data-home default
  and its permissions (0700 on macOS and Linux; a user-only ACL set with
  `icacls` on Windows), the UID and GID the services run as (the user's on
  macOS and Linux, the fixed non-root 10001 on Windows), SELinux detection on
  Linux, bind-mount path syntax, the notifier, and how `claude` is started.
  The `docker` group on Linux grants root-level privileges, which the install
  guide says [33].
- On SELinux-enforcing hosts, services that bind-mount host paths get
  `security_opt: label=disable` rather than `:z` relabeling, which would
  rewrite the labels of the user's files [32], [34].
- Hooks need no host code: the plugin's HTTP hooks post to the `intake`
  container.
- A machine that runs only Claude Code sessions needs no Docker either:
  `setup.sh install --client <host>` writes a client data home (telemetry
  settings, a plugin copy, and the spool) that sends to the stack on another
  host, typically `host.docker.internal` from a container on the stack's
  Docker host. Sessions travel over the network. Ingest reads run ledgers and
  claims from disk, so they reach it through a shared folder or, with a
  client token, as uploads the intake writes under `spool/uploads/` for
  ingest to read like mirrored runs
  ([INSTALL.md](INSTALL.md#a-client-only-install-no-docker)). On Windows an exec-form hook command must resolve to a real
  executable [16].
- State that needs a real Linux file system (ClickHouse, the collector's
  queue) lives in the named volumes `crewdash_clickhouse`,
  `crewdash_clickhouse_logs`, and `crewdash_otelcol`; the data home holds only
  files the user may read, back up, or verify.

## Choices not made

- Anomaly alerting and retention policies are enterprise-gated in the turnkey
  stacks considered (SigNoz [35], Langfuse [36]); owning detection
  keeps it free and policy-aware.
- Grafana OSS was the runner-up for the front end and stays an optional add-on
  for ad-hoc trace exploration; it would need its usage reporting turned off,
  which is on by default [37].
- Sigma, pm4py, and OCSF storage: see [DETECTIONS.md](DETECTIONS.md#rule-format).

## References

[1] OpenTelemetry, "opentelemetry-collector-releases v0.162.0," GitHub. Accessed: Oct. 11, 2026. [Online]. Available: https://github.com/open-telemetry/opentelemetry-collector-releases/releases/tag/v0.162.0

[2] OpenTelemetry, "otel/opentelemetry-collector-contrib tag 0.162.0," Docker Hub API. Accessed: Oct. 11, 2026. [Online]. Available: https://hub.docker.com/v2/repositories/otel/opentelemetry-collector-contrib/tags/0.162.0

[3] ClickHouse, "ClickHouse releases," GitHub. Accessed: Oct. 11, 2026. [Online]. Available: https://github.com/ClickHouse/ClickHouse/releases

[4] ClickHouse, "clickhouse/clickhouse-server tag 26.8.24.9," Docker Hub API. Accessed: Oct. 11, 2026. [Online]. Available: https://hub.docker.com/v2/repositories/clickhouse/clickhouse-server/tags/26.8.24.9

[5] S. Ramírez, "Server-Sent Events (SSE)," FastAPI documentation. Accessed: Oct. 11, 2026. [Online]. Available: https://fastapi.tiangolo.com/tutorial/server-sent-events/

[6] Snowflake, "streamlit 1.65.0," PyPI. Accessed: Oct. 11, 2026. [Online]. Available: https://pypi.org/project/streamlit/

[7] Snowflake, "API reference," Streamlit Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://docs.streamlit.io/develop/api-reference

[8] Docker Official Images, "python tag 3.12.15-slim-trixie," Docker Hub API. Accessed: Oct. 11, 2026. [Online]. Available: https://hub.docker.com/v2/repositories/library/python/tags/3.12.15-slim-trixie

[9] ClickHouse, "ClickHouse server Docker image," GitHub. Accessed: Oct. 11, 2026. [Online]. Available: https://github.com/ClickHouse/ClickHouse/blob/master/docker/server/README.md

[10] ClickHouse, "Configuration files," ClickHouse Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://clickhouse.com/docs/operations/configuration-files

[11] OpenTelemetry, "ClickHouse exporter," opentelemetry-collector-contrib, GitHub. Accessed: Oct. 11, 2026. [Online]. Available: https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/main/exporter/clickhouseexporter/README.md

[12] Anthropic, "Monitoring," Claude Code Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://code.claude.com/docs/en/monitoring-usage

[13] Anthropic, "Monitoring," Claude Code Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://code.claude.com/docs/en/monitoring-usage

[14] Anthropic, "Plugins overview," Claude Code Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://code.claude.com/docs/en/plugins/overview

[15] Anthropic, "Create a marketplace," Claude Code Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://code.claude.com/docs/en/plugins/create-marketplace

[16] Anthropic, "Hooks reference," Claude Code Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://code.claude.com/docs/en/hooks

[17] Anthropic, "Hooks reference," Claude Code Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://code.claude.com/docs/en/hooks

[18] Anthropic, "Add components to a plugin," Claude Code Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://code.claude.com/docs/en/plugins/components

[19] Traceloop, "OpenLLMetry," GitHub. Accessed: Oct. 11, 2026. [Online]. Available: https://github.com/traceloop/openllmetry

[20] Arize AI, "OpenInference," GitHub. Accessed: Oct. 11, 2026. [Online]. Available: https://github.com/Arize-ai/openinference

[21] OpenTelemetry, "OTTL functions," opentelemetry-collector-contrib, GitHub. Accessed: Oct. 11, 2026. [Online]. Available: https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/main/pkg/ottl/ottlfuncs/README.md

[22] OpenTelemetry, "semantic-conventions-genai," GitHub. Accessed: Oct. 11, 2026. [Online]. Available: https://github.com/open-telemetry/semantic-conventions-genai

[23] OpenTelemetry, "semantic-conventions-genai head commit," GitHub API. Accessed: Oct. 11, 2026. [Online]. Available: https://api.github.com/repos/open-telemetry/semantic-conventions-genai/commits/main

[24] Anthropic, "Hooks reference," Claude Code Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://code.claude.com/docs/en/hooks

[25] Anthropic, "Subagents," Claude Code Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://code.claude.com/docs/en/sub-agents

[26] Snowflake, "st.mermaid_chart," Streamlit Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://docs.streamlit.io/develop/api-reference/charts/st.mermaid_chart

[27] Mermaid, "mermaid (npm registry, latest)," npm registry. Accessed: Oct. 11, 2026. [Online]. Available: https://registry.npmjs.org/mermaid/latest

[28] Snowflake, "config.toml," Streamlit Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://docs.streamlit.io/develop/api-reference/configuration/config.toml

[29] Docker, "Install Docker Engine," Docker Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://docs.docker.com/engine/install/

[30] Docker, "Docker Desktop WSL 2 backend on Windows," Docker Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://docs.docker.com/desktop/features/wsl/

[31] Docker, "Port publishing and mapping," Docker Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://docs.docker.com/engine/network/port-publishing/

[32] Docker, "Bind mounts," Docker Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://docs.docker.com/engine/storage/bind-mounts/

[33] Docker, "Linux post-installation steps for Docker Engine," Docker Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://docs.docker.com/engine/install/linux-postinstall/

[34] Docker, "docker container run," Docker Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://docs.docker.com/reference/cli/docker/container/run/

[35] SigNoz, "Anomaly based alerts," SigNoz Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://signoz.io/docs/alerts-management/anomaly-based-alerts/

[36] Langfuse, "Enterprise License Key (self-hosted)," Langfuse Docs. Accessed: Oct. 11, 2026. [Online]. Available: https://langfuse.com/self-hosting/license-key

[37] Grafana Labs, "Configure Grafana," Grafana documentation. Accessed: Oct. 11, 2026. [Online]. Available: https://grafana.com/docs/grafana/latest/setup-grafana/configure-grafana/
