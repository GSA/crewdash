# Telemetry clause for workflow prompts

Paste the block below into a workflow prompt so that crew-dash attributes the
workflow's runs. Replace `<slug>` with the workflow's slug; `<id>` is each
run's ID, which crew-dash picks (the agent reads it from `CREW_RUN_ID`).
Nothing here changes how the workflow works; it only names where the run is
recorded and how its Claude Code sessions are started.

---

## Telemetry (crew-dash)

This workflow's runs are observed by crew-dash, a local monitoring pipeline on
this machine.

Starting a session. Start every Claude Code session that works on this
workflow, including the orchestrator's and any session that resumes earlier
work, from the project folder (the folder that holds or will hold `runs/`)
with:

```sh
crewdash claude --workflow <slug> -- <claude-args>
```

On Windows the command is `crewdash.cmd claude -Workflow <slug>`; it takes
no `--`, so pass Claude Code arguments only from a PowerShell prompt
(`crewdash.ps1 claude -Workflow <slug> -- <claude-args>`).
The first such session opens a run, `runs/<slug>/<id>/` with the id
`YYYY-MM-DD-N`; later sessions started the same way while it is open join
it, so the whole workflow is one run. `crewdash claude` exports the
telemetry settings from the crew-dash data home, loads the crew-dash hook
plugin for that session only, gives the session a tag (`CREW_SESSION_TAG`,
also `crew.session.tag` in its OpenTelemetry resource), and names the run in
the session's environment: `CREW_WORKFLOW`, `CREW_RUN_ID`, and `CREW_RUN_DIR`
(the run folder). The session and its sub-agents are attributed to that run.

Inside the session. When `CREW_RUN_ID` is set the run is already open: do
not run `crewdash run open`. Log each step to the run's ledger, and close the
run when the workflow ends (leave it open when the session hands off work to
a later one):

```sh
crewdash runlog event --run-dir runs/<slug>/<id> --step step-01 --event step_start --message "Step 1 - plan the work"
crewdash runlog event --run-dir runs/<slug>/<id> --step step-01 --event step_end --message "Step 1 done"
crewdash run close <slug> <id> --status complete
```

`--run-dir "$CREW_RUN_DIR"` names the same folder from anywhere; `--status`
is `complete`, `failed`, `blocked`, or `abandoned`. A session started with
plain `crewdash claude` declares the run itself, as the workflow's first
action, with `crewdash run open <slug>` from the project folder. A session
started some other way is attributed by its working folder and time window,
or stays unattributed. The slug and id may hold letters, digits, and
`. _ : / -` only; use one slug for the workflow.

Where the run is recorded. The ledger is `runs/<slug>/<id>/events.jsonl` and
the optional run record `runs/<slug>/<id>/data/run.json`, inside the project
folder. crew-dash reads both in place when the folder is under a workspace
root it mounts; otherwise the `crewdash` commands keep a copy of the ledger
in its data home, which it reads instead (the run record is then not read).
A run is identified by the project folder, the slug, and the id together.

What is collected: IDs, names, counts, timings, sizes, and statuses of
sessions, sub-agents, prompts (as IDs), model calls, tool calls, hooks, and
the ledger and run-record fields; token counts and cost; SHA-256 hashes and
byte lengths of prompt, tool, and message text; the session's working folder.

What is not collected: prompt text, assistant messages, tool arguments, tool
output, transcript message content, raw API bodies, system prompts, and the
signed-in email (stored only as a hash). Do not set any `OTEL_LOG_*` content
switch to `1`, and do not turn on crew-dash's `content` switches for this
workflow.

All of it stays on this machine: crew-dash publishes its ports on
`127.0.0.1` only and sends nothing elsewhere.
