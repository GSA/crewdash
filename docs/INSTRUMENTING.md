# Instrumenting agents

crew-dash receives OpenTelemetry (OTLP) on `127.0.0.1:4317` (gRPC) and
`127.0.0.1:4318` (HTTP), and hook events on `127.0.0.1:8503` (from a container
on the same Docker host, the same ports at `host.docker.internal`; see
[INSTALL.md](INSTALL.md#reaching-crew-dash-from-another-container)). Anything that
exports OTLP can send to it; Claude Code gets first-class treatment (hooks,
transcript metadata, lineage, attribution). The collector redacts and
normalizes everything before it is stored.

## Claude Code

Two ways, described in full in [INSTALL.md](INSTALL.md#collection-modes):

- **Per session**: start Claude Code through the wrapper. It exports
  `<data home>/claude.env`, loads the hook plugin for that session only, and,
  with `--workflow`, opens the workflow's run in the current folder or joins
  its open run ([step by step](INSTALL.md#tracking-a-workflow-run-step-by-step)).

  ```sh
  crewdash claude --workflow <slug>
  ```

- **Every session**: copy the variables from `claude.env` into the `env` block
  of `~/.claude/settings.json` and install the `crewdash-hooks` plugin.
  Project settings (`.claude/settings*.json` in a repository) cannot set the
  exporter variables.

What Claude Code sends once telemetry is on:

| Signal | Content |
|---|---|
| Metrics | `claude_code.session.count`, `lines_of_code.count`, `pull_request.count`, `commit.count`, `cost.usage`, `token.usage` (types input, output, cacheRead, cacheCreation), `code_edit_tool.decision`, `active_time.total` |
| Log events | `user_prompt`, `assistant_response`, `tool_result`, `tool_decision`, `api_request`, `api_error`, `api_retries_exhausted`, `permission_mode_changed`, `mcp_server_connection`, `plugin_loaded`, `hook_execution_complete`, `subagent_completed`, `compaction`, and others; correlated by `session.id`, `prompt.id`, `event.sequence`, and `tool_use_id` |
| Traces (beta, `CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1`) | `claude_code.interaction` → `llm_request`, `hook`, `tool` → `tool.blocked_on_user`, `tool.execution`; sub-agent spans nest under the parent's tool span and carry `agent_id` and `parent_agent_id` |
| Hooks (plugin) | SessionStart, UserPromptSubmit, PreToolUse, PostToolUse, PostToolUseFailure, PermissionDenied, SubagentStart, SubagentStop, Stop, StopFailure, PreCompact, ConfigChange, SessionEnd |

`query_source` on the cost and token metrics is `main`, `subagent`, or
`auxiliary`. The sub-agent tool is `Agent` (renamed from `Task`; both names
are matched). A hook URL takes no variables, so the plugin posts to the fixed
`http://127.0.0.1:8503/v1/hooks`; OpenTelemetry variables are not passed to
hooks either. A client-only install writes its own plugin copy that posts to
the stack's host instead, through `curl` command hooks, because Claude Code
blocks HTTP hooks whose host resolves to a private address
([INSTALL.md](INSTALL.md#a-client-only-install-no-docker)).

## Run attribution

A run is keyed by `(crew.project, crew.workflow, crew.run.id)`. `crew.project`
is the workspace-relative folder that holds `runs/` (for a mirrored ledger,
the folder's name; for an uploaded one, the client token's scope). A session joins a run, in
order, by:

1. a run it declared: `crewdash claude --workflow <slug>` when it started
   the session, or `crewdash run open <slug> [<id>]` run by the agent inside
   a session that `crewdash claude` started, writes the run's `run_start`
   line (or joins the open run) and a claim for the session's tag
   (`<data home>/spool/claims/<tag>.json`; the tag is `CREW_SESSION_TAG` in
   the session's environment and `crew.session.tag` in its OTel resource;
   a client install with a token uploads the claim, which the stack keeps in
   `spool/uploads/claims/` with the token's scope as the project);
2. its launch resource attributes (`crew.run.id` with `crew.workflow`), set
   by `crewdash claude --workflow <slug>` or `--run <id>`, or by
   `OTEL_RESOURCE_ATTRIBUTES` in its environment;
3. any working folder it reported under the run's project folder, with its
   time window overlapping the run's; with several runs of that project, the
   run open at the session's last event (then the latest started);
4. otherwise it stays unattributed and is counted as such.

The first two tie the session to one run for its whole life; a folder match
follows the session into a rerun. The recommended route is
`crewdash claude --workflow <slug>`: the run is declared before the first
event, and the session's environment names it (`CREW_WORKFLOW`,
`CREW_RUN_ID`, `CREW_RUN_DIR`). The hook plugin's `crewdash-run` skill
teaches the agent to use that run (or, in a session started without
`--workflow`, to open one with `crewdash run open`), log its steps with
`crewdash runlog event`, and close it with `crewdash run close`. The project
folder does not have to be under a workspace root
([INSTALL.md](INSTALL.md#declared-runs-crewdash-run-open-and-crewdash-run-close)).

`OTEL_RESOURCE_ATTRIBUTES` takes comma-separated `key=value` pairs with no
spaces; custom keys do not override standard ones.

## Claude Agent SDK

Two routes; neither has been run end to end in this release:

- The OpenInference project instruments the Claude Agent SDK and exports to any
  OTel-compatible collector. Point its OTLP exporter at `127.0.0.1:4317`
  (gRPC) or `http://127.0.0.1:4318` (HTTP). The package name is not recorded in
  this repository's source register; take it from the OpenInference
  repository.
- Whether the SDK passes the `claude.env` variables through to the Claude Code
  process it drives, so that native telemetry flows unchanged, is unverified.

Set `OTEL_RESOURCE_ATTRIBUTES=crew.workflow=<slug>,crew.run.id=<run-id>` in the
process environment either way, so the spans carry the run attributes.

## Other frameworks: OpenLLMetry and OpenInference

Both are Apache-2.0 and export standard OTLP to an OpenTelemetry Collector.

| Library | Frameworks it instruments (per its repository) | Note |
|---|---|---|
| OpenLLMetry (Traceloop) | Strands, CrewAI, LangGraph, LangChain, OpenAI Agents, and others | use 0.49.2 or later, the release that stopped its own telemetry collection; crew-dash allows no component that phones home |
| OpenInference (Arize AI) | Claude Agent SDK, Google ADK, CrewAI, OpenAI Agents, Strands, LangChain | uses its own semantic conventions |

Configure the exporter with the standard OpenTelemetry SDK variables, which the
Claude Code documentation also uses; whether a given framework's SDK reads them
is up to that SDK (check its documentation):

```text
OTEL_EXPORTER_OTLP_PROTOCOL=grpc
OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4317
OTEL_RESOURCE_ATTRIBUTES=crew.workflow=<slug>,crew.run.id=<run-id>
```

**Turn content capture off in the instrumentation.** The collector deletes
content attributes by the names Claude Code uses (see below). A library that
records prompts or completions under other attribute names would have them
stored. The setting names differ per library and are not recorded in this
repository's source register.

What you get today: other-framework spans, logs, and metrics are stored in the
`otel_*` tables, with `crew.source=otel` and the normalized names added where
their attributes match the mapping. The run, session, rollup, and statistics
views are built from Claude Code's attribute and event names, so other
frameworks' telemetry is stored and queryable but not broken out on those
screens. OpenInference's own attribute names are not mapped to the GenAI
names yet.

## The OTTL mapping

The collector (`config/otelcol.yaml`) runs this pipeline for traces, metrics,
and logs:

```text
otlp -> memory_limiter -> transform/redaction -> transform -> transform/content_off -> batch -> clickhouse + file/spool
```

- `transform/redaction` runs first: it hashes `user.email` into
  `user.email_sha256`, deletes it, and deletes every content-bearing attribute
  (the list in [SECURITY.md](SECURITY.md#content-switches-that-stay-off)).
- `transform` carries `contracts/otel_mapping.yaml` `statements.always`
  verbatim: it sets `crew.source=otel` on the resource and adds the normalized
  names beside the raw ones, which are kept as received.
- `transform/content_off` carries `statements.content_off` verbatim. When
  `content.otel` is `true` in `crewdash.yaml`, the admin render step removes
  `transform/redaction` and `transform/content_off` from the pipelines and
  changes nothing else; `user.email` is still hashed.
- `batch` flushes every second; the ClickHouse exporter writes `otel_logs`,
  `otel_traces`, and `otel_metrics_*` in the `crewdash` database with a
  persistent sending queue, and the file exporter writes the redacted OTLP
  spool that the sealer archives.

The normalized names follow the OpenTelemetry GenAI semantic conventions
pinned at commit `6fd0d763a092db245a54104fc1124031eb3c51d2` (the repository has
no tagged release and is at Development stability):

| Normalized | From | Signals |
|---|---|---|
| `gen_ai.conversation.id` | `session.id` | spans, logs, metrics |
| `gen_ai.agent.id` | `agent_id` | spans |
| `gen_ai.agent.name` | `agent_type` (logs), `agent.name` (metrics) | logs, metrics |
| `gen_ai.tool.name` | `tool_name` | spans, logs |
| `gen_ai.tool.call.id` | `tool_use_id` | logs |
| `gen_ai.request.model` | `model` | logs, metrics |
| `gen_ai.usage.input_tokens` | `input_tokens + cache_read_tokens + cache_creation_tokens` | spans, logs |
| `gen_ai.usage.output_tokens` | `output_tokens` | spans, logs |
| `gen_ai.usage.cache_read.input_tokens` | `cache_read_tokens` | spans, logs |
| `gen_ai.usage.cache_write.input_tokens` | `cache_creation_tokens` | spans, logs |
| `crew.source` | constant `otel` | resource |

Each statement sets a normalized name only when the source attribute exists
and the normalized one is not already set, so a library that already emits
GenAI names keeps its own values. Claude Code itself sets no `gen_ai.usage.*`;
the input-token sum follows its documentation. The ingest service adds the
same `crew.*` names (`crew.project`, `crew.workflow`, `crew.run.id`,
`crew.step`, `crew.node`, `crew.source`) to ledger, run-record, hook, and
transcript rows.

`transform` also writes `<name>_sha256` and `<name>_bytes` twins for each
content attribute; because `transform/redaction` deletes the content first,
those twins stay empty for OTel by default. Whether OTTL's `Len` counts bytes
or characters is not documented, so the store relies on the lengths Claude Code
reports itself.

## Checking that data arrives

- The dashboard's **Health** page shows every health check, the end-to-end
  canary lag against its target, validation failures, free disk, and the
  last audit seal.
- `crewdash doctor` reaches the collector's health check and every service.
- A new Claude Code session appears on the **Overview** screen within seconds
  (target: event to screen at p95 within 15 s, metrics within 30 s).
