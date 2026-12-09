# Detections

The `detect` service runs the rules in `detections/DET-nn.yaml` against the
store and writes findings to the `detections` table. The dashboard's
**Anomalies** page shows them live, the API serves them at `/v1/detections`,
and `crewdash notify` raises a desktop notification for the ones that are
pushed. This page lists every rule, the tiers, and the alert budget.

## Rule format

Each rule file follows `contracts/detection.schema.json`: `id`, `title`,
`description`, `status`, `tier`, `severity`, an optional `escalation`, `inputs`
(the stored columns it reads), `schedule`, the detector (`python`: a named
function in `crewdash.detect`), `params` (its thresholds), `fixture`,
`budget`, and `refs`. The thresholds were set on labelled synthetic fixtures
and calibrated on real history; parameter values quoted below are the
calibrated ones, frozen after a second calibration round confirmed them, and
the rule file stays the authority for their current
values.

The format is in-house rather than Sigma: most rules are windowed, sequence, or
baseline logic that Sigma expresses poorly, and pySigma is LGPL-2.1-only
[1]. Conformance is a footprint check against the declared step order
rather than pm4py, which is AGPL-3.0-or-later [2]. The `detections` table
borrows the field names and `severity_id` values of OCSF 1.9.0's Detection
Finding (`finding_uid`, `analytic_uid`, `finding_title`, and so on); storage is
not converted to OCSF [3].

A detection row carries evidence pointers (event IDs and the rule's query
parameters), never content. Severity is ordinal: `info < low < medium < high`.

Besides the numbered sources, the rules refer to five documents by name and
section: the OWASP Top 10 for Agentic Applications 2026 (codes `ASInn`), OWASP
Agentic AI Threats and Mitigations 1.0 (codes `Tn`), NIST SP 800-53 Rev. 5
(control IDs), the Microsoft AI Red Team's Taxonomy of Failure Modes in Agentic
AI Systems 2.0 ("Microsoft taxonomy"), and the report "Diagnosing and
Optimizing Agentic Workflows for Efficiency" ("efficiency report"), plus
Clubhouse guides by file name. They are local documents without a URL, so
they are named here rather than numbered.

## Tiers

| Tier | Kind | When it runs |
|---|---|---|
| 1 | deterministic rules | every batch of hook, ledger, or run-record rows (an OTel batch at most every 30 s), and a heartbeat every 60 s; a Tier 1 alert on clean history is a bug |
| 2 | baselines | every 5 minutes (DET-23 weekly) |
| 3 | sequence and conformance | when a step (`step_end`), sub-agent (SubagentStop), or session (SessionEnd) closes, over a 30-day window; otherwise a heartbeat row every 60 s |
| 4 | multivariate outliers | designed, not built (DET-19 is deferred) |

Tier 2 compares a value with the same workflow's last 20 runs or 7 days using
the modified z-score `(x - median) / (1.4826 * MAD)` with a threshold of 3.5,
plus EWMA and CUSUM for slow drift. A study of step-telemetry-only monitoring
found that CUSUM alarms catch most agent failures at a fixed false-alarm
budget [4]. Until a workflow has 8 runs of history, Tier 2 rules use fixed
defaults. Tier 4 would rank per-run feature vectors with scikit-learn's
IsolationForest [5], worth building only after about 200 runs.

## The rules

| ID | Tier | Severity | Title | Route |
|---|---|---|---|---|
| DET-01 | 1 | low | Parallel network requests in a policy-bound run | digest |
| DET-02 | 1 | medium | Agent cap breach | push, capped |
| DET-03 | 1 | low | Ledger contract violation | digest |
| DET-04 | 1 | low | Temporal violation | digest |
| DET-05 | 1 | high | Settings or permission tampering | push |
| DET-07 | 1 | high | Content or secret in storage | push |
| DET-08 | 1 | medium | Tool-definition drift | push, capped |
| DET-09 | 1 | medium | Telemetry or detector gap | push, capped |
| DET-10 | 1 | info | Instruction-shaped text in a tool result (high when correlated) | dashboard |
| DET-11 | 2 | medium | Cost or token spike | push, capped |
| DET-12 | 2 | medium | Error and retry surge | push, capped |
| DET-13 | 2 | medium | Stalled run or long gate wait | push, capped |
| DET-14 | 2 | low | Step or agent duration outlier | digest |
| DET-15 | 3 | medium | Runaway loop | push, capped |
| DET-16 | 3 | info | Rare tool transition (low after 30 sessions) | dashboard |
| DET-17 | 3 | low | Conformance deviation | digest |
| DET-18 | 3 | medium | Permission-denial burst | push, capped |
| DET-19 | 4 | info | Multivariate run outlier (deferred) | dashboard |
| DET-20 | 1 | high | Sensitive read then egress | push |
| DET-21 | 1 | medium | Hard cost or token ceiling (high at 100%) | push, capped |
| DET-22 | 1 | high | Integrity break | push |
| DET-23 | 2 | info | Tool-mix drift (weekly) | dashboard |

The route is the rule file's `budget.route`, which names where its severity
goes under the [alert budget](#alert-budget-and-digest); a rule whose severity
is raised by escalation is routed again at the raised severity.

### DET-01 Parallel network requests in a policy-bound run

- Watches: interval overlap (at least `min_overlap_seconds`, 1) of two
  network operations in one attributed run (`require_attributed_run`):
  request spans, `WebSearch` or `WebFetch` tool spans (`network_tools`), and
  network Bash calls.
  Classifying a Bash call as network needs an intake flag the store does not
  have yet, so today the rule sees the web tools and request spans.
- Inputs: `hook_events` (session, event name, tool name, `tool_use_id`, time,
  duration); `sessions` (run key); `otel_traces` (span name, time, duration,
  session and tool attributes).
- Reference: `api_request.md`.

### DET-02 Agent cap breach

- Watches: open sub-agents (SubagentStart without SubagentStop) above the
  run's `agents.cap`, or above `default_alive_cap` (10) when the run declares
  no cap.
- Inputs: `hook_events` (event name, session, agent, time); `sessions` (run
  key, open agents); `runs_index` (agent cap).
- Reference: the run contract's agent cap.

### DET-03 Ledger contract violation

- Watches: a ledger event outside the closed set, an invalid enum value,
  `gate_requested` after its `gate_resolved`, or a missing required field;
  a line invalid only for a reason in `ignore_reasons` (`oversized`) is
  skipped.
- Inputs: `ledger_events` (run key, line number, event, validity and the
  reasons, detail presence).
- Reference: `logging_reporting.md`.

### DET-04 Temporal violation

- Watches: a stamp later than ingest time (beyond `future_skew_seconds`,
  300), an out-of-order `ts` within a ledger, or a `created` stamp later than
  `updated`.
- Inputs: `ledger_events` (run key, stamps, order flag, ingest time);
  `run_records` (run key, created, stamps, ingest time).
- Reference: `temporal_check.md`.

### DET-05 Settings or permission tampering

- Watches: a tool's write to `.claude/settings*.json` or `hooks.json`
  (`settings_globs`; the intake's settings-path flag), or
  `permission_mode_changed` to `bypassPermissions`
  (`blocked_permission_modes`), both high. A ConfigChange
  hook (Claude Code reporting that the user's own settings changed) is a
  separate low finding, since Claude Code rewrites `~/.claude/settings.json`
  itself (amended 2026-10-17; it used to push as tampering).
- Inputs: `hook_events` (session, event name, tool name, settings-path flag,
  config source and file path, permission mode); `otel_logs` (event name,
  session).
- Reference: OWASP Top 10 for Agentic Applications, ASI03.

### DET-07 Content or secret in storage

- Watches: a content-class field present while its `crewdash.yaml` content
  switch is off (high: the broken promise), or a stored value or an
  intake-flagged pass-through matching `contracts/secret_patterns.yaml`
  (`secret_patterns`) at confidence `medium` or above
  (`secret_min_confidence`); that one is medium: the text was hashed, not
  kept, so a secret passed through a tool. It reports presence and pattern
  IDs, never values.
- Inputs: every content-class column: the hook content fields and the intake's
  secret-pattern IDs, transcript message content, and the OTel content
  attributes on logs, spans, and the `tool.output` span event.
- Reference: the data-handling rules ([SECURITY.md](SECURITY.md)).

### DET-08 Tool-definition drift

- Watches: a first-seen MCP server, plugin, or hook for a workflow. Hashing an
  MCP tool's description to detect drift, as tool-pinning scanners do
  [6], is not possible from the signals Claude Code sends, so the rule
  watches `hook_registered`, `plugin_loaded`, and `mcp_server_connection`
  events and first-seen `mcp_server` values on hook events, against the last
  `first_seen_lookback_days` (30); the volatile attribute keys
  (`volatile_attribute_keys`: the event name, stamps, session and prompt
  ids, durations, status) do not make an extension new.
- Inputs: `hook_events` (session, MCP server, tool name); `otel_logs` (time,
  event name, session, plugin attributes).
- References: [6]; Microsoft taxonomy §5.2; OWASP Top 10 for Agentic
  Applications, ASI04.

### DET-09 Telemetry or detector gap

- Watches: hook events without OTel events, or the reverse, for
  `source_gap_seconds` (300), as one finding per session and silent source
  that counts the silences
  (OTel `api_request` records alone, a long model turn, do not make the hooks
  silent); a session active in the last hour with neither hooks nor
  telemetry (`dark_session_seconds`, 3600), which was started without
  `crewdash claude` (low); a detector tier that has not written a run row in
  `detector_schedule_multiplier` (2) times its schedule
  (`tier1_heartbeat_seconds` 60, `tier2_heartbeat_seconds` 300,
  `tier3_heartbeat_seconds` 60; info, one per tier, and none while the
  ingest heartbeat paused too, which is the host asleep). A running ledger's silence is DET-13's. Amended 2026-10-17: the
  rule used to write a new medium row for every silence and every tier
  pause, 77% of all findings, and spent the medium push budget daily.
- Inputs: `hook_events` (session, time); `otel_logs` (time, session, event
  name); `sessions` (session, last event); `pipeline_health` (component,
  check, time).
- Reference: NIST SP 800-53 AU-5.

### DET-10 Instruction-shaped text in a tool result

- Watches: the intake's pattern flag on a tool result (info), as one finding
  per session, prompt, and pattern set that counts the flagged results. The
  editing tools' results (`echo_tools`: `Write`, `Edit`, `MultiEdit`,
  `NotebookEdit`) echo the agent's own input and are not screened. Raised to
  high when DET-20 fires, an egress tool (`egress_tools`: `WebFetch`,
  `WebSearch`) follows in the same turn, or a write tool (`write_tools`: the
  editing tools and `Bash`) is among the next `follow_within_calls` (3)
  calls: a result obeyed at once. Amended
  2026-10-17: any later Bash call used to count as a follow-up, so nearly
  every flagged result was high.
- Inputs: `hook_events` (session, `prompt_id`, event name, tool name, time,
  injection flag and pattern IDs, sensitive-path flag).
- References: `contentSecurity_promptInjectionScreening_guide.md`; NIST SP
  800-53 SI-4(16).

### DET-11 Cost or token spike

- Watches: per-run token and cost totals against the same workflow's
  baseline: modified z-score above 3.5, plus EWMA and CUSUM drift; until 8
  runs of history exist, fixed per-run cold-start ceilings
  (`cold_start_max_tokens` 2000000000, `cold_start_max_cost_usd` 20.0). Per
  session, telemetry cost above `session_cost_per_day_usd` (100) a day over
  the time the session has been open, a day at least (added 2026-10-17; no
  session-level cost rule existed).
- Inputs: `agg_hourly` (hour, workflow, run, session, input and output tokens,
  cost); `runs_index` (workflow, cost).
- References: OWASP Agentic AI Threats and Mitigations, T4; NIST SP 800-53
  SI-4(13).

### DET-12 Error and retry surge

- Watches: error, retry, failed-tool, API-error, and StopFailure rates above
  the workflow's baseline (modified z-score above 3.5); retry amplification
  above 1.5 (`retry_amplification_max`); until 8 runs of history exist, fixed
  cold-start defaults (a failure rate above 0.5 over at least 6 calls, or
  `cold_start_error_count` 20 errors).
- Retry amplification is the run-efficiency API's `retry_amplification`
  (`contracts/api.openapi.yaml`, Efficiency): attempts over distinct work
  items. Attempts are the run's `item_complete` plus `retry` ledger lines; an
  item is one (node, `detail.queue_idx`) among its `item_complete` lines, and a
  line without `queue_idx` is an item of its own. Steps do not enter it. A run
  without `item_complete` lines has no figure and is not scored on it.
- Inputs: `agg_hourly` (hour, workflow, errors, retries, tool calls and
  failures, API errors); `hook_events` (event name, stop error); `runs_index`
  (retries); `ledger_events` (event, node, detail).
- References: `Production Agent Control Plane.md`; efficiency report §7.13.

### DET-13 Stalled run or long gate wait

- Watches: no events for longer than 3 times the workflow's p95 inter-event
  gap (`default_stall_seconds` 900 until `min_history_gaps` 20 gaps exist,
  `min_stall_seconds` 1800 at least) while the run is running, as one low
  finding per run that is updated while the stall lasts; a run with no
  ledger event for `no_progress_seconds` (43200, 12 hours), a medium finding
  of its own; a gate wait above `gate_wait_sla_seconds` (14400). Amended
  2026-10-17: a stall used to be a new medium row each time, 15 for one run.
- Inputs: `runs_index` (workflow, status, last event, gates requested, gate
  wait); `ledger_events` (run key, event, time).
- Reference: efficiency report §3.2.

### DET-14 Step or agent duration outlier

- Watches: a step or agent duration above twice its own p95 history; without
  history, above its contract deadline. Until 8 runs of history exist, the
  cold-start limits are `cold_start_max_step_seconds` 126400 for a step and
  `cold_start_max_agent_seconds` 7200 for an agent.
- Inputs: `ledger_events` (run key, step, node, event, time); `hook_events`
  (agent, agent type, event name, time).
- Reference: efficiency report §6.3.

### DET-15 Runaway loop

- Watches: the same `(tool_name, args hash)` `repeat_threshold` (6) or more
  times in a session window of `session_window_seconds` (3600), or a
  repeating cycle of period `max_cycle_period` (4) or less, repeated
  `min_cycle_repeats` (3) times over at least `min_cycle_calls` (6) calls,
  in the last `recent_calls` (20). The args hash is the intake's
  `tool_input_sha256`.
- Inputs: `hook_events` (session, agent, event name, tool name,
  `tool_input_sha256`, time).
- Runs when a sub-agent or session closes.
- References: OWASP Top 10 for Agentic Applications, ASI08; [4].

### DET-16 Rare tool transition

- Watches: a first-seen tool transition (info) until the workflow has
  `min_sessions` (30) sessions; then a Markov transition probability with
  add-one smoothing (`smoothing` 1) below `p_min` (0.01) (low). A workflow's first `min_baseline_sessions` (5) sessions only
  build the baseline and raise nothing.
- Inputs: `hook_events` (session, event name, tool name, time); `sessions`
  (workflow).
- Runs when a session closes.
- Reference: OWASP Top 10 for Agentic Applications, ASI02.

### DET-17 Conformance deviation

- Watches: observed step and sub-step edges against the declared order:
  skipped, repeated, or undeclared nodes. Runs regardless of the run's final
  status. The run's observed graph draws undeclared nodes with a distinct
  shape and dashed edges.
- Inputs: `ledger_events` (run key, line number, event, step, node);
  `run_records` (run key, declared steps, document).
- Runs when a step closes.
- Reference: efficiency report §6.2.

### DET-18 Permission-denial burst

- Watches: `tool_decision` rejects (`reject_decisions`) or PermissionDenied
  events clustered in a session: `burst_count` (3) or more within
  `burst_window_seconds` (120).
- Inputs: `hook_events` (session, event name, tool name, time); `otel_logs`
  (time, event name, decision, session).
- Runs when a sub-agent or session closes.
- Reference: OWASP Top 10 for Agentic Applications, ASI03.

### DET-19 Multivariate run outlier (deferred)

- Watches: an IsolationForest ranking of per-run feature vectors, info
  severity, once `min_runs` (200) exist. Status `deferred`: not built in this
  release (no `python` key, so it loads into the catalog and never runs).
- Inputs: `runs_index`.
- Reference: [5].

### DET-20 Sensitive read then egress

- Watches: a read of a sensitive path (secret patterns, `.env`, credential
  stores, or a configured glob, `configured_globs`, empty by default; the
  intake's sensitive-path flag) followed by an outbound tool (`egress_tools`:
  `WebFetch`, `WebSearch`) in the same session.
- Inputs: `hook_events` (session, event name, tool name, time, sensitive-path
  flag and rule IDs, target path hash).
- References: OWASP Top 10 for Agentic Applications, ASI02; NIST SP 800-53
  SI-4(18).

### DET-21 Hard cost or token ceiling

- Watches: per-run or per-session token and cost totals against the run's
  declared budget (from its run record), which is always checked, and any
  ceiling the operator configures: medium when approaching it
  (`warn_fraction` 0.8), high at 100%. There is no built-in token or cost
  ceiling: `ceiling_tokens` and `ceiling_cost_usd` ship as 0, which means not
  configured; set a positive value to configure one.
- Inputs: `runs_index` (run key, tokens, cost); `sessions` (session, tokens,
  cost); `run_records` (run key, document).
- Reference: OWASP Agentic AI Threats and Mitigations, T4.

### DET-22 Integrity break

- Watches: an audit hash-chain mismatch, a store row count that falls, or a
  `run.json` changed more than `after_end_grace_seconds` (600) after
  `run_end`. The chain and row-count checks arrive as `pipeline_health`
  readings.
- Inputs: `run_records` (run key, content hash, after-run-end flag);
  `pipeline_health` (component, check, status, value).
- References: NIST SP 800-53 AU-9(3); [3].

### DET-23 Tool-mix drift (weekly)

- Watches: the Jensen-Shannon divergence of a workflow's tool distribution
  this week against its trailing `baseline_weeks` (4), above `jsd_threshold`
  (0.1), once the baseline holds `min_baseline_calls` (20) and the week
  `min_week_calls` (10). Five weeks of tool calls outlive the
  30-day hot retention of hook events, so the rule reads the per-tool daily
  rollup `agg_tool_daily`.
- Inputs: `agg_tool_daily` (day, project, workflow, tool name, tool calls).
- Reference: NIST SP 800-53 SI-4(13).

### DET-06 Pipeline self-check

DET-06 from the first catalog, a non-loopback listener or egress from the
pipeline itself, is a `crewdash doctor` check (`det06_self_check`), not a rule
file. It runs on demand, each time you run `crewdash doctor`; it does not run
hourly and the `detect` service does not run it, so it writes no
`detections` row and takes no part in the alert budget.

- Watches: a listener on one of the project's published ports that is not on
  `127.0.0.1`, and an established or opening TCP connection from an edge
  container (api, ui, intake, collector) to an address outside the private,
  loopback, and link-local ranges. Any finding fails the check; missing
  evidence makes it a warning.
- Inputs: evidence the host script saves under `<data home>/logs/det06/`
  before `admin doctor` runs: the host's listening sockets on the published
  ports (`lsof` on macOS, `ss` on Linux and WSL, `Get-NetTCPConnection` on
  Windows) and the TCP tables of the edge containers (the collector's through
  a throwaway container on its network namespace). Findings carry addresses
  and ports only.
- Output: `[ok|warn|fail] det06_self_check` in the doctor report and, when
  doctor probes the services, one `pipeline_health` reading (component
  `self_check`, check `det06`).
- Reference: NIST SP 800-53 SI-4.

## Alert budget and digest

"Push" means the finding is raised as a desktop notification when
`crewdash notify` runs on the host ([OPERATIONS.md](OPERATIONS.md#notifications)).
The dashboard shows every finding whatever its decision, with the decision
in the Anomalies table's Push column; the UI raises no pop-up of its own.

- **High** pushes immediately.
- **Medium** pushes up to 3 a day in total (`alerts.medium_pushed_per_day`),
  then joins the digest.
- **Low** goes to the daily digest.
- **Info** stays on the dashboard.
- At most 5 pushed alerts a day across all rules
  (`alerts.max_pushed_per_day`); a high alert past that cap joins the digest.
- A rule's own `budget.max_per_day`, when set, sends its alerts past that cap
  to the digest.

Days are UTC calendar days. The decision is made once, when a finding is first
written, and stored as `push_decision` (`push`, `digest`, or `dashboard`); an
update of the same finding keeps its decision, and a severity raise is routed
again. The digest is the set of a day's findings whose `push_decision` is
`digest`; filter `/v1/detections` by `since` and severity to read it. A rule
that would exceed its share on clean history does not ship until it is
re-thresholded. Both limits live in `crewdash.yaml` under `alerts`.

Acknowledging a finding (`POST /v1/detections/{finding_uid}/ack`, or the
dashboard) uses the `crewdash_ack` database user, which may insert only into
`detections`.

## Evaluation

Each rule has a labelled synthetic injection and a near-miss negative. Rules
are scored by recall over the labelled injections, precision over all alerts,
and alerts per day on clean replayed history, at a fixed false-alarm budget
rather than as AUROC [4]. Runtime-verification studies trace most false
positives to traces that lack approvals and timestamps [7], which is why
every source logs both.

## References

[1] SigmaHQ, "pySigma (PyPI JSON)," PyPI. Accessed: Oct. 11, 2026. [Online]. Available: https://pypi.org/pypi/pysigma/json

[2] pm4py, "pm4py (PyPI JSON)," PyPI. Accessed: Oct. 11, 2026. [Online]. Available: https://pypi.org/pypi/pm4py/json

[3] OCSF, "ocsf-schema releases," GitHub. Accessed: Oct. 11, 2026. [Online]. Available: https://github.com/ocsf/ocsf-schema/releases

[4] S. Dubey, "Real-Time Detection and Repair of LLM Agent Failures," 2026, arXiv:2608.02464.

[5] scikit-learn developers, "scikit-learn (PyPI JSON)," PyPI. Accessed: Oct. 11, 2026. [Online]. Available: https://pypi.org/pypi/scikit-learn/json

[6] L. Beurer-Kellner and M. Fischer, "Introducing MCP-Scan: Protecting MCP with Invariant," Invariant Labs. Accessed: Oct. 11, 2026. [Online]. Available: https://invariantlabs.ai/blog/introducing-mcp-scan

[7] N. Kekatos et al., "Formal Runtime Verification for Tool-Using LLM Agents: An Offline Same-Benchmark Study on AgentDojo and STAC," 2026, arXiv:2610.09793.
