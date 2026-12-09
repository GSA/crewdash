---
name: crewdash-run
description: Start, log, and close a crew-dash tracked workflow run from inside a Claude Code session started with `crewdash claude`. Use when a workflow file is executed in this session, or when the user asks to track a run.
---

# Tracked workflow runs (crew-dash)

This session was started with `crewdash claude`, so crew-dash already collects
its hooks and telemetry and the environment carries `CREW_SESSION_TAG`. A run
becomes visible on the dashboard the moment it is open for this session;
nothing else has to be set up, and the project folder can be anywhere.

## First: is the run already open?

Check the environment before anything else:

```sh
printf '%s %s %s\n' "${CREW_WORKFLOW:-}" "${CREW_RUN_ID:-}" "${CREW_RUN_DIR:-}"
```

- **All three are set**: the session was started with
  `crewdash claude --workflow <slug>`, which already opened (or joined) the
  run `$CREW_WORKFLOW/$CREW_RUN_ID` and attributed this session to it. Do
  **not** open another run. Log to `"$CREW_RUN_DIR"` and close that run at
  the end (below). If the workflow resumes earlier work (a handoff file, for
  example), it is still this run.
- **Not set**: open the run yourself before the workflow's first step, from
  the project folder (the folder that holds or will hold `runs/`):

  ```sh
  crewdash run open <slug>
  ```

  `<slug>` is the workflow's slug (the `runs/<slug>/` folder name; letters,
  digits, and `. _ : / -` only). Use the same slug every time this workflow
  runs. The command picks the run id (`YYYY-MM-DD-N`), prints it, writes
  `run_start` to `runs/<slug>/<id>/events.jsonl`, and declares the run for
  this session, so every sub-agent and tool call of the session is
  attributed to it. Pass the id as a second argument to name the run:
  `crewdash run open <slug> <id>`.

## Log the run as it goes

Each step writes a `step_start` and a `step_end` line, and errors, retries,
gates, and artifacts their own events. With the run opened by the launcher,
use `"$CREW_RUN_DIR"`; otherwise `runs/<slug>/<id>` from the project folder:

```sh
crewdash runlog event --run-dir "$CREW_RUN_DIR" --step step-01 \
  --event step_start --message "Step 1 - <what it does>"
crewdash runlog event --run-dir "$CREW_RUN_DIR" --step step-01 \
  --event step_end --message "Step 1 done"
```

The event names are `run_start`, `run_end`, `step_start`, `step_end`,
`batch_start`, `batch_complete`, `gate_requested`, `gate_resolved`,
`artifact_written`, `item_complete`, `check_result`, `retry`, `error`,
`budget`, `handoff`, and `note` (`contracts/event.schema.json` in the
crew-dash repository). `--step` is `run` or `step-NN`. Keep
`data/run.json` current if the workflow writes a run record; it is optional.

## Close the run

When the workflow finishes, close the run with its outcome:

```sh
crewdash run close "${CREW_WORKFLOW:-<slug>}" "${CREW_RUN_ID:-<id>}" --status complete
```

`--status` is one of `complete`, `failed`, `blocked`, `abandoned`. If the
session ends with work still to do (a handoff), leave the run open: the next
session started with `crewdash claude --workflow <slug>` joins it.

## Rules

- One run per workflow execution. Never run `crewdash run open` when
  `CREW_RUN_ID` is set; if `crewdash run open` says the run is already open,
  use its id with `runlog` and `run close`.
- Run `run open` and `run close` from the project folder; `runlog` works from
  anywhere with `--run-dir "$CREW_RUN_DIR"`.
- Never put prompt text, tool arguments, tool output, or secrets in event
  messages or details: crew-dash stores the ledger as written.
- The `crewdash` command is on `PATH` when `~/.crewdash/bin` is; otherwise
  call it as `~/.crewdash/bin/crewdash`.
