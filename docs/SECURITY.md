# Security

crew-dash collects agent telemetry, which is sensitive: transcripts hold
prompts, tool output, file contents, and sometimes secrets. This page says what
the pipeline protects, how, and what it never stores. Sources and versions are
in [ARCHITECTURE.md](ARCHITECTURE.md).

## Threat model in brief

crew-dash is a single-user install on one machine. It trusts the machine's
owner and the Docker engine, and treats everything it ingests as untrusted
data.

| Threat | Defence |
|---|---|
| Another device on the network reaches a service | every published port binds `127.0.0.1` only; ClickHouse publishes nothing |
| A web page in your browser talks to the API (DNS rebinding, cross-origin reads) | the API answers only a `Host` header naming an allowed host and its port, sends no CORS headers, and sets a strict Content-Security-Policy |
| A web page in your browser posts to the hook intake | the intake refuses a POST that carries an `Origin` header (403) or whose Content-Type is not `application/json` (415) before it reads the body |
| Prompt, tool, or transcript content lands on disk | content-logging switches stay off at the source; the intake hashes hook content in memory; the collector deletes content attributes; DET-07 alarms on any content or secret that reaches storage |
| Ledger or hook text carries instructions or markup | it is data: graph labels are escaped character by character and never reach Mermaid syntax; instruction-shaped tool results are flagged (DET-10) |
| Someone edits stored history | the audit archive is hash-chained and its daily checkpoints are signed; DET-22 watches chain breaks and falling row counts |
| Settings or permissions are changed under an agent | DET-05 flags writes to Claude Code settings, hook, and permission files and a switch to `bypassPermissions` |
| A compromised container reaches further | non-root, read-only, no capabilities, `no-new-privileges`, PID limits, and an internal network for the store |
| A dependency or image changes underneath | images pinned by digest, Python packages installed with `--require-hashes`, no component that phones home |

Out of scope by design: multi-user access, SSO, TLS, remote collection over a
network, and cloud hosting. Anyone who can act as your user account can read the
data home, and anyone in the `docker` group can control the host.

## Network exposure

- Published on `127.0.0.1` only: 8501 (dashboard), 8502 (API), 4317 and 4318
  (OTLP), 8503 (hook intake). Docker's default publishes on every address; the
  Compose file always prefixes `127.0.0.1:`.
- Two networks. `backend` is `internal: true` and every service joins it;
  ClickHouse is on `backend` only, with no published port and no route out.
  `edge` carries only the four services that publish ports (collector,
  intake, API, UI).
- `edge` is an ordinary bridge network, so those four containers could open
  outbound connections; none of them is configured to (Streamlit usage
  statistics are off, ClickHouse crash reports are off, and no component
  phones home). `crewdash doctor` runs the DET-06 self-check on demand: it
  fails on a listener on a published port that is not on `127.0.0.1` and on a
  connection from an edge container to a non-private address, and, when it
  probes the services, records the result as a `pipeline_health` reading. It
  is not scheduled and is not a rule
  file ([OPERATIONS.md](OPERATIONS.md#doctor)).
- Inside a container, the services that publish a port listen on every
  container interface, because a published port reaches a container through
  its network interface, not its loopback. That address is configuration
  (`CREWDASH_BIND_HOST` from `docker/compose.defaults.env`), never a literal in
  code; the host side stays on `127.0.0.1`.
- The API checks the `Host` header against `allowed_hosts` (default
  `127.0.0.1`, `localhost`) and the API port, and answers anything else with
  400. Every response carries `Content-Security-Policy: default-src 'none';
  frame-ancestors 'none'`, `X-Content-Type-Options: nosniff`,
  `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, and
  `Cross-Origin-Resource-Policy: same-origin`.
- The hook intake on 8503 accepts `POST /v1/hooks` from Claude Code's hooks,
  which send `application/json` and no `Origin` header. A page in a browser
  can post to `127.0.0.1` without a preflight only with a form content type,
  and always with an `Origin` header, so the intake refuses a POST carrying
  `Origin` with 403 (Problem `forbidden_origin`) and one whose Content-Type
  is not `application/json` with 415 (`unsupported_type`), before reading
  the body. Any other method on that path is 405, any other path 404, a body
  over the hard cap 413. Every refusal is recorded without its body in
  `<data home>/spool/hooks/errors.jsonl`, which `crewdash doctor` summarizes
  (`intake_errors`). An accepted post is queued before the reply is sent, so
  a client that sees the answer and then asks for a flush finds it queued;
  posts dropped because the queue was full are counted in the same file.
- A client-only install (`install --client <host>`) changes nothing on the
  stack: its ports stay on `127.0.0.1`, and the client reaches them through
  Docker Desktop's `host.docker.internal` (or a tunnel the operator sets up).
  Its telemetry and hooks travel unencrypted, as they do on one host, so keep
  the client on the same machine or behind a tunnel. The client sends an
  allowed `Host` header (`127.0.0.1:<api port>`) to the API rather than
  widening `allowed_hosts`. Without a client token the client data home
  holds no secrets: only `claude.env`, the plugin copy, `crewdash.yaml`, and
  the spool (or a link to the stack's spool, which then shares claims and
  ledger mirrors with it).
- Run uploads from a client (`POST /v1/runs/ledger`, `/v1/runs/claim`, `GET
  /v1/runs/token` on the intake) exist only while an unrevoked client token
  is registered; otherwise those paths answer 404. Tokens are made on the
  stack's host (`crewdash client-token new`), written once to
  `<data home>/client-tokens/<name>.token` (0600) for hand-over, and kept in
  `<data home>/tokens/client_tokens.json` as SHA-256 digests only, mounted
  read-only into the intake and compared in constant time. On the client the
  token sits in `client-token.header` (0600) and reaches `curl` through
  `-H @file`, never a command line. Each token carries a scope; the intake
  derives every path from it (`spool/uploads/runs/<scope>/runs/<workflow>/<run id>/`,
  names limited to one folder name, symlinks refused), so a client cannot
  write outside its project or take over another client's claim. Uploads
  are append-only at the length the stack holds, every line must match
  `contracts/event.schema.json` (no extra fields, a closed event list), lines
  after `run_end` are refused, a body is at most 1 MiB and a ledger 64 MiB,
  and a POST with an `Origin` header is refused. Refusals go to
  `spool/hooks/errors.jsonl` like hook refusals; each accepted upload is
  recorded, without content, in `spool/uploads/accepted.jsonl` (token name,
  scope, offset, length, SHA-256). The token travels in clear over the same
  unencrypted link as telemetry, so the tunnel advice above applies; revoke
  a token with `crewdash client-token revoke --name <name>`. Uploads are not
  sealed into the audit archive.
- The dashboard (Streamlit) keeps XSRF and CORS protection on, limits
  `server.allowedHosts` to `localhost` and `127.0.0.1`, turns off static
  serving and usage statistics, and shows only error types. Streamlit has no
  CSP setting. Mermaid graphs are drawn by Streamlit's bundled renderer with
  `securityLevel` strict and shown as an image, so no graph runs a script.

## Container hardening

Every service, ClickHouse included:

- runs as a non-root user: your UID and GID on macOS and Linux, the fixed ID
  10001 on Windows;
- has a read-only root file system, with a tmpfs `/tmp`;
- drops all Linux capabilities (`cap_drop: [ALL]`);
- sets `no-new-privileges:true`;
- has a PID limit (256; 4096 for ClickHouse, whose thread pools count against
  it);
- logs to `json-file`, rotated at 10 MB, 3 files.

ClickHouse runs as the installing user with its data and logs in named volumes,
so its entrypoint never changes ownership and needs no capability. The
collector image has no shell; its health check is probed from the `ingest`
container. The one-shot `admin` container that install runs before Compose
files exist has no network at all (`--network none`).

On SELinux-enforcing Linux hosts, `compose.selinux.yaml` sets
`label=disable` on every service instead of `:z`/`:Z` relabeling, which would
rewrite the labels of your own workspace and transcripts.

## Database users and grants

ClickHouse's SQL access management stays off for every user. Users are defined
in `config/clickhouse/users.d/crewdash.yaml`:

| User | Profile | Grants | Used by |
|---|---|---|---|
| `default` | read-only | `SELECT ON system.one`; loopback only | the container's own health check |
| `crewdash_writer` | read-write | `CREATE DATABASE ON crewdash.*`; `SELECT, INSERT, ALTER, CREATE TABLE, CREATE VIEW, DROP TABLE, DROP VIEW, TRUNCATE, OPTIMIZE, SHOW TABLES ON crewdash.*` | ingest, sealer, detect, migrate, the collector's exporter |
| `crewdash_reader` | `readonly: 2` (no writes; query settings allowed) | `SELECT ON crewdash.*` | API and UI |
| `crewdash_ack` | read-write | `SELECT, INSERT ON crewdash.detections` | API and UI, to acknowledge detections |

Passwords are 32 letters and digits, generated once by `admin secrets` into
`<data home>/compose/secrets/` (folder 0700, files 0600), passed to containers
as Compose file secrets, and never written into a config file. The image's
`CLICKHOUSE_USER`, `CLICKHOUSE_PASSWORD`, and `CLICKHOUSE_SKIP_USER_SETUP`
variables are never set. Existing passwords are kept, never rotated; password
rotation is not automated in this release.

## Content switches that stay off

Content is any prompt, tool argument, tool output, or message text. Every
stored field has a class in `contracts/fields.csv`: `meta` (IDs, names, counts,
timings, sizes, statuses), `hash` (SHA-256 of a normalized value), or
`content`. Content is never stored unless you turn on a named switch.

At the source, Claude Code's switches are set off by `crewdash claude` (from
`claude.env`): `OTEL_LOG_USER_PROMPTS=0`, `OTEL_LOG_ASSISTANT_RESPONSES=0`
(it falls back to the prompts switch when unset, so it is set explicitly),
`OTEL_LOG_TOOL_DETAILS=0`, `OTEL_LOG_TOOL_CONTENT=0`, and
`OTEL_LOG_RAW_API_BODIES` unset. `crewdash doctor` fails when `claude.env`
says otherwise.

In crew-dash, `crewdash.yaml` has one switch per source, all `false`:

```yaml
content:
  hooks: false
  transcripts: false
  otel: false
```

They are read from that file only: no environment variable can turn content
storage on. `crewdash doctor` warns when one is on.

Redaction runs in layers, so one misconfigured source cannot write content to
disk:

1. **Source**: Claude Code's content switches stay off.
2. **Intake**: hook content fields (`prompt`, `tool_input`, `tool_response`,
   `last_assistant_message`, `error`, `error_details`, `reason`,
   `session_title`, `background_tasks`, `session_crons`, `custom_instructions`)
   are screened, then replaced by their SHA-256 and byte length in memory,
   before the spool line is written. Unknown top-level keys are recorded by
   name only, their values dropped.
3. **Collector**: the first processor hashes `user.email` into
   `user.email_sha256` and deletes every content-bearing attribute Claude Code
   can send (`prompt`, `prompt_text`, the assistant `response`,
   `tool_parameters`, `tool_input`, API `body`, `system_prompt`, span
   `user_prompt`, `file_path`, `new_context`, `response.model_output`, and the
   `tool.output` span event's attributes).
4. **Detection**: DET-07 raises a high alert when a content-class field is
   present while its switch is off, and a medium one when a stored value or
   an intake-flagged pass-through matches `contracts/secret_patterns.yaml`
   ("secret-shaped text passed through a tool (hashed, not stored)"). It
   reports presence and pattern IDs, never values.

The collector deletes content by attribute name. Frameworks other than Claude
Code may send content under other names; turn content capture off in their
instrumentation (see [INSTRUMENTING.md](INSTRUMENTING.md)).

## Audit hash chain and signing key

The `sealer` writes every redacted spool line into
`<data home>/audit/YYYY/MM/DD.ndjson` as a canonical JSON record whose `hash` is
the SHA-256 of the record and whose `prev` is the previous record's hash (64
zeros before the first), so the chain runs across days. Each day has a
checkpoint (`DD.ckpt.json`) signed with Ed25519 (`DD.sig`); a closed day is
compressed to `DD.ndjson.zst`. `crewdash audit verify` checks it offline with
only the archive and the public key.

- The signing key is `<data home>/keys/audit_ed25519.pem` (PKCS#8 PEM, mode
  0600), generated once at install; its public half is
  `keys/audit_ed25519.pub.pem`. The `sealer` mounts `keys/` read-only.
- Copy the public half off the machine. A verifier holding an outside copy of
  the key and of an older archive (a backup) can detect a replaced key or
  deleted days, which the archive alone cannot.
- `uninstall --purge` deletes both halves with the data home. The teardown
  scripts first copy the public half, never the signing key, into the backups
  folder they keep, so its archive copies stay verifiable while nothing can
  sign for that archive again.
- The archive holds only redacted lines, so it holds no content. It is
  append-only, and a store restore never overwrites it.

## What is never stored

By default, and in every test:

- prompt text, assistant messages, tool arguments, and tool output;
- transcript message content (only its SHA-256 and byte length);
- raw API request and response bodies, and system prompts;
- the signed-in user's email (only its SHA-256);
- passwords or keys in any table, log, or config file;
- content in detection rows: a detection carries evidence pointers (event IDs
  and the rule's query parameters), never values.

Stored as `meta`, in the local store only: IDs, names, counts, timings, sizes,
statuses, and paths such as a session's working folder, which drives project
attribution. The repository never holds data its users gather: committed
fixtures are synthetic.

What the host scripts write outside Docker: the data home itself (0700) and
its rendered files, the run ledger lines that `crewdash run open`, `run
close`, `runlog event`, and `claude --workflow` append under the project
folder you run them from (and, for a folder under no workspace root, the
copy of that ledger in `<data home>/spool/runs/`, a 0700 folder), and the
claim `<data home>/spool/claims/<tag>.json` (the folder is
0700) that names the run a `crewdash claude` session declared. A claim holds
IDs, the project folder's path, and time stamps, never content; the session
tag it is named after is 16 random hex characters, so a claim cannot be
forged for a session without its environment.

## Supply chain

- The collector, ClickHouse, and Python base images are pinned by multi-arch
  index digest in `docker/images.lock` and `docker/compose.yaml`.
- The app image installs Python packages from the hash-locked
  `requirements.txt` with `--require-hashes` (from `.wheels/` with no index
  when building offline).
- A prebuilt image may be published later; until then `install` builds
  locally.
