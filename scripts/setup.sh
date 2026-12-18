#!/bin/sh
# crewdash: the crew-dash setup script for macOS, Linux, and WSL 2 (POSIX sh;
# also runs under BusyBox sh). scripts/setup.ps1 is its PowerShell twin for
# Windows: the same commands, options, steps, order, and --dry-run plan.
#
# The only prerequisite is Docker with Compose v2. This script runs docker
# commands and simple file operations only; every step that needs logic runs
# in the one-shot admin container (crewdash-svc admin <task>). install copies
# this script to $CREWDASH_HOME/bin/crewdash, so the checkout is not needed
# afterwards; it never edits shell profiles or PATH.
#
#   sh scripts/setup.sh [command] [options]
#
# Commands: install (default), upgrade, uninstall [--purge [--yes]], up, down,
#   status [--json], logs [service], doctor [--json], backfill, backup,
#   restore [backup], audit verify, claude [--run <id>] [--workflow <slug>]
#   [-- <claude args>], notify, run open <slug> [<id>] [--status running],
#   run close <slug> <id> [--status <status>], runlog event --run-dir <dir>
#   --step <step> --event <event> --message <text> [--level <level>]
#   [--detail '<json object>'].
# Options: --data-home <dir>, --workspace <dir> (repeatable),
#   --transcripts <dir>, --ports ui=<n>,api=<n>,otlp_grpc=<n>,otlp_http=<n>,
#   --image <ref>, --offline, --dry-run, --project <name>, --client <host>,
#   --spool <dir>, -h | --help.
#
# install --client <host> writes a client data home instead (no Docker):
# telemetry, hooks, and the commands claude, run, runlog, and notify talk to
# the stack at <host>; see the client section below.
#
# claude gives the session a tag (CREW_SESSION_TAG, 16 lowercase hex
# characters from /dev/urandom; also crew.session.tag in the OTel resource);
# with --workflow it also opens that workflow's run in the current folder, or
# joins its open run (--run names one), as run open does.
# run open and run close are host-only commands (no docker): run from a
# project folder, they append run_start and run_end to
# runs/<slug>/<id>/events.jsonl, and, inside a crewdash claude session, write
# the claim <data home>/spool/claims/<tag>.json that attributes the session to
# the run. runlog event appends any one ledger line; its --detail is appended
# as given and not validated as JSON. A project folder under no workspace root
# of <data home>/crewdash.yaml gets its ledgers mirrored to <data home>/spool/
# runs/<folder name>/runs/..., which ingest reads with the other spools.
#
# The data home is --data-home, else an installed copy's own (bin/..), else
# CREWDASH_HOME, else ~/.crewdash. --project (else the data home's rendered
# value, else CREWDASH_PROJECT, else crewdash) names the Compose project, its
# image tags
# (<project>:local, <project>:rollback), and its volumes, so a drill can run
# next to the live stack with its own --data-home and --ports. Only a project
# other than crewdash may move the intake port (--ports intake=<n>), and
# Claude Code's hooks, which post to 8503, will not reach it.
# CREWDASH_MIN_MEMORY_BYTES overrides the memory floor (default 4 GiB).
#
# --dry-run prints the plan on stdout, one docker command per line, with host
# paths as placeholders (<DATA_HOME>, <REPO>, <WORKSPACE_n>, <TRANSCRIPTS>,
# <PROJECT_DIR>, <RUN_DIR>, <MIRROR_DIR>), the services' IDs as <UID>:<GID>,
# and host facts as <HOST_CURL>, <STAMP>, <session-tag>, and <ts>. Read-only
# preflight probes still run; nothing is created, pulled, built, or started.
#
# Exit codes (contracts/cli.yaml): 0 success; 1 unexpected failure; 2 usage
# error; 3 preflight failed, or a run command refused (folder outside the
# workspace roots, run already open or closed); 4 Docker unreachable or
# Compose v2 missing; 5 services not healthy; 6 migration failed (an upgrade
# has rolled back); 7 rollback failed; 8 not installed; 9 aborted; 10 audit
# verification failed; 11 doctor found problems.
#
# Test hook: CREWDASH_SETUP_PLATFORM forces the
# platform (macos | linux | wsl).

set -eu

DEFAULT_PROJECT=crewdash
# The intake port the hook plugin's URL names; fixed for the default project.
INTAKE_PORT=8503
LONG_RUNNING="collector intake clickhouse ingest sealer detect api ui"
# Design defaults (unverified):
# the memory floor Docker must report (CREWDASH_MIN_MEMORY_BYTES overrides
# it), and the oldest Compose v2 trusted to support "up --wait", long-syntax
# binds with create_host_path, and profiles.
DEFAULT_MIN_MEMORY_BYTES=4294967296
COMPOSE_MIN_VERSION=2.24.0
# Set by set_project: PROJECT, LOCAL_IMAGE, ROLLBACK_IMAGE, VOLUMES.
PROJECT=$DEFAULT_PROJECT
NL='
'
TAB=$(printf '\t')
CR=$(printf '\r')

E_FAIL=1
E_USAGE=2
E_PREFLIGHT=3
E_DOCKER=4
E_HEALTH=5
E_MIGRATE=6
E_ROLLBACK=7
E_NOT_INSTALLED=8
E_ABORTED=9
E_DOCTOR=11
# run and runlog refusals share the preflight code (contracts/cli.yaml).
E_REFUSED=3

# The ledger events contracts/event.schema.json accepts, the step pattern,
# and the levels; a runlog event outside them is a usage error.
LEDGER_EVENTS="run_start run_end step_start step_end batch_start batch_complete gate_requested gate_resolved artifact_written item_complete check_result retry error budget handoff note"
LEDGER_LEVELS="debug info warn error"
RUN_STATUSES="complete failed blocked abandoned"

# --------------------------------------------------------------- messages

say() {
    printf '%s\n' "$*" >&2
}

die() {
    _code=$1
    shift
    say "crewdash: $*"
    exit "$_code"
}

step() {
    if [ "$DRY_RUN" = 0 ]; then
        say "==> $*"
    fi
}

usage() {
    cat <<'EOF'
usage: crewdash [command] [options]

commands:
  install            take a clean data home to a healthy stack (default)
  install --client <host> [--spool <dir> | --token-file <file>]
                     client only, no Docker: send this machine's Claude Code
                     sessions to the stack at <host> (for example
                     host.docker.internal from a container); --spool names
                     the stack's spool folder mounted here, --token-file a
                     client token, so runs reach the stack (by upload)
  upgrade            back up, rebuild or pull, migrate, restart; roll back on failure
  uninstall [--purge [--yes]]
                     stop and remove the services; --purge also deletes data
                     after a backup and a typed "yes" (--yes skips the prompt)
  up | down          start or stop the services
  status [--json]    service health
  logs [service]     service logs
  doctor [--json]    diagnose the installation
  backfill           re-ingest every configured source
  backup             write a store backup into the data home
  restore [backup]   restore a backup (the newest by default)
  audit verify       verify the audit archive offline
  client-token new --name <name> [--scope <project>] | list | revoke --name <name>
                     tokens that let client installs upload their runs; new
                     writes the token once to <data home>/client-tokens/
  sync               client with a token: upload the current folder's run
                     ledgers and claims the stack does not hold yet
  claude [--run <id>] [--workflow <slug>] [-- <claude args>]
                     start Claude Code with telemetry, the hook plugin, and a
                     session tag (CREW_SESSION_TAG); with --workflow, open the
                     workflow's run in the current folder or join its open run
  notify             desktop notifications for pushed alerts
  run open <slug> [<id>] [--status running]
                     declare a run from the project folder: create
                     runs/<slug>/<id>/ and append run_start to its ledger
                     (mirrored to the data home when the folder is under no
                     workspace root)
  run close <slug> <id> [--status complete|failed|blocked|abandoned]
                     append run_end to a declared run's ledger
  runlog event --run-dir <dir> --step <step> --event <event> --message <text>
               [--level debug|info|warn|error] [--detail '<json object>']
                     append one line to <dir>/events.jsonl (the detail is
                     appended as given, not validated as JSON)

options:
  --data-home <dir>    data home (default: ~/.crewdash)
  --workspace <dir>    workspace root to mount read-only (repeatable)
  --transcripts <dir>  Claude Code transcripts (default: ~/.claude/projects)
  --ports ui=<n>,api=<n>,otlp_grpc=<n>,otlp_http=<n>
                       host ports (the intake port stays 8503)
  --image <ref>        pull this app image instead of building one
  --offline            build from .wheels/ and skip pulls
  --dry-run            print the plan; change nothing
  --project <name>     Compose project (default crewdash; a drill uses its own,
                       which may also move the intake with --ports intake=<n>)
  --client <host>      install: client only, for a stack at <host>
  --spool <dir>        install --client: the stack's <data home>/spool, mounted here
  --token-file <file>  install --client: a client token; runs upload to the stack
  --name, --scope      client-token: the token's name and its project name

In a client data home, status and doctor check the stack's endpoints, and
upgrade, up, down, logs, backfill, backup, restore, audit, and client-token
are refused.
EOF
}

usage_error() {
    say "crewdash: $*"
    say "run 'crewdash --help' for usage"
    exit "$E_USAGE"
}

# run_usage / runlog_usage: the sub-command's usage on stderr; always a usage
# error (exit 2), also for -h, because the sub-command did not run.
run_usage() {
    say "usage: crewdash run open <slug> [<id>] [--status running]"
    say "       crewdash run close <slug> <id> [--status complete|failed|blocked|abandoned]"
    say "Run from the project folder (the one holding runs/); under a workspace root"
    say "of <data home>/crewdash.yaml ingest reads the ledger in place, elsewhere a"
    say "copy is kept in <data home>/spool/runs. <slug> and <id> hold letters, digits, and"
    say ". _ : / - only; <id> defaults to <UTC date>-N."
    exit "$E_USAGE"
}

runlog_usage() {
    say "usage: crewdash runlog event --run-dir <dir> --step <step> --event <event>"
    say "           --message <text> [--level debug|info|warn|error] [--detail '<json object>']"
    say "<step> is run or step-NN; <event> is one of: $LEDGER_EVENTS."
    say "--detail is appended as given (it must start with { and end with }); it is"
    say "not validated as JSON."
    exit "$E_USAGE"
}

# ------------------------------------------------------------ plan output

# subst <text> <from> <to>: replace every occurrence; result in REPLY.
subst() {
    _s_text=$1
    _s_out=''
    if [ -z "$2" ]; then
        REPLY=$_s_text
        return 0
    fi
    while :; do
        case $_s_text in
            *"$2"*)
                _s_out=$_s_out${_s_text%%"$2"*}$3
                _s_text=${_s_text#*"$2"}
                ;;
            *) break ;;
        esac
    done
    REPLY=$_s_out$_s_text
}

# The placeholder table: "path<TAB>placeholder" lines, longest path first.
PH_TABLE=''

ph_add() {
    # Blank lines are harmless: ph_sort and placeholders skip them.
    if [ -n "$1" ]; then
        PH_TABLE="$PH_TABLE$NL$1$TAB$2"
    fi
}

ph_sort() {
    PH_TABLE=$(printf '%s' "$PH_TABLE" \
        | awk -F "$TAB" 'NF == 2 { printf "%d\t%s\t%s\n", length($1), $1, $2 }' \
        | sort -t "$TAB" -k1,1nr -k3,3 \
        | cut -f2-)
}

# placeholders <text>: host paths replaced; result in REPLY.
placeholders() {
    _p_text=$1
    while IFS="$TAB" read -r _p_path _p_name; do
        if [ -n "$_p_path" ]; then
            subst "$_p_text" "$_p_path" "$_p_name"
            _p_text=$REPLY
        fi
    done <<EOF
$PH_TABLE
EOF
    REPLY=$_p_text
}

# plan_cmd <args...>: print one command line of the plan.
plan_cmd() {
    _pc_line=''
    _pc_prev=''
    for _pc_arg in "$@"; do
        if [ "$_pc_arg" = "$SVC_UID:$SVC_GID" ]; then
            _pc_shown='<UID>:<GID>'
        elif [ "$_pc_prev" = --uid ]; then
            _pc_shown='<UID>'
        elif [ "$_pc_prev" = --gid ]; then
            _pc_shown='<GID>'
        elif [ "$_pc_prev" = --host-curl ]; then
            _pc_shown='<HOST_CURL>'
        else
            placeholders "$_pc_arg"
            _pc_shown=$REPLY
            case $_pc_shown in
                '' | *' '*) _pc_shown="'$_pc_shown'" ;;
            esac
        fi
        _pc_line="${_pc_line:+$_pc_line }$_pc_shown"
        _pc_prev=$_pc_arg
    done
    printf '%s\n' "$_pc_line"
}

# plan_text <text>: print a non-docker plan line (file:, exec:, note:).
plan_text() {
    if [ "$DRY_RUN" = 1 ]; then
        placeholders "$1"
        printf '%s\n' "$REPLY"
    fi
}

# Every docker call reads stdin from /dev/null: "docker compose run" would
# otherwise consume input meant for this script (the --purge confirmation).

# docker_probe <args...>: a read-only docker call, also run in a dry run;
# stdout lands in PROBE_OUT.
docker_probe() {
    if [ "$DRY_RUN" = 1 ]; then
        plan_cmd docker "$@"
    fi
    PROBE_OUT=''
    if PROBE_OUT=$(docker "$@" 2>/dev/null </dev/null); then
        return 0
    else
        return $?
    fi
}

# docker_do <args...>: a docker call that changes something; printed only in
# a dry run.
docker_do() {
    if [ "$DRY_RUN" = 1 ]; then
        plan_cmd docker "$@"
        return 0
    fi
    docker "$@" </dev/null
}

# ----------------------------------------------------------- arguments

COMMAND=''
DATA_HOME_OPT=''
WORKSPACES=''
TRANSCRIPTS_OPT=''
PORTS_OPT=''
IMAGE_OPT=''
PROJECT_OPT=''
CLIENT_OPT=''
CLIENT_SPOOL=''
CLIENT_TOKEN_FILE=''
CT_SUB=''
CT_NAME=''
CT_SCOPE=''
CLIENT_SERVER=''
OFFLINE=0
DRY_RUN=0
PURGE=0
YES=0
JSON=0
RUN_ID=''
WORKFLOW=''
EXTRA=''
SVC_UID=''
SVC_GID=''
# run <sub> <slug> [<id>] [--status]; runlog event and its options.
RUN_SUB=''
RUN_SLUG=''
RUN_RUNID=''
STATUS_OPT=''
RL_SUB=''
RL_RUN_DIR=''
RL_STEP=''
RL_EVENT=''
RL_MESSAGE=''
RL_LEVEL=''
RL_DETAIL=''

need_value() {
    if [ "$#" -lt 2 ] || [ -z "$2" ]; then
        usage_error "$1 needs a value"
    fi
}

check_path_text() {
    case $2 in
        *"$NL"* | *"$TAB"* | *,*)
            usage_error "$1: paths with a newline, tab, or comma are not supported"
            ;;
    esac
}

add_workspace() {
    check_path_text --workspace "$1"
    WORKSPACES="$WORKSPACES$1$NL"
}

# run_positional <word>: the sub-command, slug, and id of "run", in order.
run_positional() {
    if [ -z "$RUN_SUB" ]; then
        case $1 in
            open | close) RUN_SUB=$1 ;;
            *) usage_error "unknown command: run $1 (use run open or run close)" ;;
        esac
    elif [ -z "$RUN_SLUG" ]; then
        RUN_SLUG=$1
    elif [ -z "$RUN_RUNID" ]; then
        RUN_RUNID=$1
    else
        usage_error "unexpected argument: $1"
    fi
}

set_command() {
    if [ -n "$COMMAND" ]; then
        if [ "$COMMAND" = logs ] || [ "$COMMAND" = restore ]; then
            if [ -n "$EXTRA" ]; then
                usage_error "unexpected argument: $1"
            fi
            EXTRA=$1
            return 0
        fi
        if [ "$COMMAND" = run ]; then
            run_positional "$1"
            return 0
        fi
        if [ "$COMMAND" = client-token ] && [ -z "$CT_SUB" ]; then
            case $1 in
                new | list | revoke) CT_SUB=$1 ;;
                *) usage_error "unknown command: client-token $1 (use new, list, or revoke)" ;;
            esac
            return 0
        fi
        if [ "$COMMAND" = runlog ] && [ -z "$RL_SUB" ]; then
            if [ "$1" != event ]; then
                usage_error "unknown command: runlog $1 (use runlog event)"
            fi
            RL_SUB=event
            return 0
        fi
        usage_error "unexpected argument: $1"
    fi
    case $1 in
        install | upgrade | uninstall | up | down | status | logs | doctor | \
            backfill | backup | restore | claude | notify | run | runlog | sync | \
            client-token)
            COMMAND=$1
            ;;
        audit) COMMAND=audit ;;
        help)
            usage
            exit 0
            ;;
        *) usage_error "unknown command: $1" ;;
    esac
}

# ------------------------------------------------------------ platform

detect_platform() {
    PLATFORM=${CREWDASH_SETUP_PLATFORM:-}
    if [ -z "$PLATFORM" ]; then
        case $(uname -s) in
            Darwin) PLATFORM=macos ;;
            Linux)
                if grep -qi microsoft /proc/version 2>/dev/null; then
                    PLATFORM=wsl
                else
                    PLATFORM=linux
                fi
                ;;
            MINGW* | MSYS* | CYGWIN*) PLATFORM=windows ;;
            *) PLATFORM=linux ;;
        esac
    fi
    case $PLATFORM in
        macos | linux | wsl) ;;
        windows)
            die "$E_PREFLIGHT" "on Windows, run scripts/setup.ps1 in PowerShell" \
                "(Docker Desktop with the WSL 2 based engine)"
            ;;
        *) usage_error "CREWDASH_SETUP_PLATFORM must be macos, linux, or wsl" ;;
    esac
    SVC_UID=$(id -u)
    SVC_GID=$(id -g)
    SELINUX=0
    if [ "$PLATFORM" = linux ]; then
        if command -v getenforce >/dev/null 2>&1; then
            if [ "$(getenforce 2>/dev/null || true)" = Enforcing ]; then
                SELINUX=1
            fi
        elif [ -r /sys/fs/selinux/enforce ]; then
            if [ "$(cat /sys/fs/selinux/enforce 2>/dev/null || true)" = 1 ]; then
                SELINUX=1
            fi
        fi
    fi
}

# abspath <path>: absolute, physical when the path exists; result in REPLY.
abspath() {
    case $1 in
        /*) REPLY=$1 ;;
        *) REPLY=$(pwd -P)/$1 ;;
    esac
    if [ -d "$REPLY" ]; then
        REPLY=$(CDPATH='' cd -- "$REPLY" && pwd -P)
    fi
}

resolve_paths() {
    _script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
    SCRIPT_FILE=$_script_dir/$(basename -- "$0")
    REPO=''
    if [ -f "$_script_dir/../docker/Dockerfile" ]; then
        REPO=$(CDPATH='' cd -- "$_script_dir/.." && pwd -P)
    fi
    # Data home: --data-home, then an installed copy's own data home (bin/..
    # holding compose/compose.yaml), then CREWDASH_HOME, then the default. A
    # drill's installed copy must never fall through to the live data home.
    if [ -n "$DATA_HOME_OPT" ]; then
        _dh=$DATA_HOME_OPT
    elif [ "$(basename -- "$_script_dir")" = bin ] \
        && [ -f "$_script_dir/../compose/compose.yaml" ]; then
        _dh=$_script_dir/..
    elif [ "$(basename -- "$_script_dir")" = bin ] \
        && grep -q '^mode: client$' "$_script_dir/../crewdash.yaml" 2>/dev/null; then
        # A client install's own copy (install --client).
        _dh=$_script_dir/..
    elif [ -n "${CREWDASH_HOME:-}" ]; then
        _dh=$CREWDASH_HOME
    else
        _dh=${HOME:?HOME is not set}/.crewdash
    fi
    check_path_text --data-home "$_dh"
    abspath "$_dh"
    DH=$REPLY
    case $DH in
        / | "${HOME:-/}") die "$E_USAGE" "refusing data home $DH" ;;
    esac
    TRANSCRIPTS=''
    if [ -n "$TRANSCRIPTS_OPT" ]; then
        check_path_text --transcripts "$TRANSCRIPTS_OPT"
        abspath "$TRANSCRIPTS_OPT"
        TRANSCRIPTS=$REPLY
    elif [ ! -f "$DH/crewdash.yaml" ] && [ -d "${HOME:-}/.claude/projects" ]; then
        # First install: the Claude Code default, when it exists.
        abspath "$HOME/.claude/projects"
        TRANSCRIPTS=$REPLY
    fi
    _ws_abs=''
    _ws_n=0
    while IFS= read -r _ws; do
        if [ -n "$_ws" ]; then
            abspath "$_ws"
            _ws_abs="$_ws_abs$REPLY$NL"
            _ws_n=$((_ws_n + 1))
            ph_add "$REPLY" "<WORKSPACE_$_ws_n>"
        fi
    done <<EOF
$WORKSPACES
EOF
    WORKSPACES=$_ws_abs
    ph_add "$DH" '<DATA_HOME>'
    ph_add "$REPO" '<REPO>'
    ph_add "$TRANSCRIPTS" '<TRANSCRIPTS>'
    ph_add "$SCRIPT_FILE" '<SCRIPT>'
    ph_sort
}

# env_value <name> <default>: a value from the rendered .env; result in REPLY.
env_value() {
    REPLY=''
    if [ -f "$DH/compose/.env" ]; then
        REPLY=$(sed -n "s/^$1=//p" "$DH/compose/.env" | tail -n 1)
    fi
    if [ -z "$REPLY" ]; then
        REPLY=$2
    fi
}

# set_project: the Compose project (--project, then the chosen data home's
# rendered CREWDASH_PROJECT, then the CREWDASH_PROJECT variable, then
# crewdash) and what is named after it; the memory floor.
set_project() {
    PROJECT=$PROJECT_OPT
    if [ -z "$PROJECT" ]; then
        env_value CREWDASH_PROJECT "${CREWDASH_PROJECT:-$DEFAULT_PROJECT}"
        PROJECT=$REPLY
    fi
    # Explicit character lists: a range such as a-z can follow the locale.
    _lower=abcdefghijklmnopqrstuvwxyz0123456789
    case $PROJECT in
        [$_lower]*) ;;
        *) usage_error "--project: start with a lowercase letter or a digit" ;;
    esac
    case $PROJECT in
        *[!${_lower}_-]*) usage_error "--project: use lowercase letters, digits, - and _" ;;
    esac
    if [ "${#PROJECT}" -gt 63 ]; then
        usage_error "--project: at most 63 characters"
    fi
    LOCAL_IMAGE=$PROJECT:local
    ROLLBACK_IMAGE=$PROJECT:rollback
    # The named volumes docker/compose.yaml declares for the project; down
    # --volumes removes them.
    VOLUMES="${PROJECT}_clickhouse, ${PROJECT}_clickhouse_logs, ${PROJECT}_otelcol"
    MIN_MEMORY_BYTES=${CREWDASH_MIN_MEMORY_BYTES:-$DEFAULT_MIN_MEMORY_BYTES}
    case $MIN_MEMORY_BYTES in
        '' | *[!0-9]*) usage_error "CREWDASH_MIN_MEMORY_BYTES must be a number of bytes" ;;
    esac
}

set_ports() {
    env_value CREWDASH_PORT_UI 8501
    PORT_UI=$REPLY
    env_value CREWDASH_PORT_API 8502
    PORT_API=$REPLY
    env_value CREWDASH_PORT_OTLP_GRPC 4317
    PORT_OTLP_GRPC=$REPLY
    env_value CREWDASH_PORT_OTLP_HTTP 4318
    PORT_OTLP_HTTP=$REPLY
    PORT_INTAKE=$INTAKE_PORT
    if [ "$PROJECT" != "$DEFAULT_PROJECT" ]; then
        env_value CREWDASH_PORT_INTAKE "$INTAKE_PORT"
        PORT_INTAKE=$REPLY
    fi
    _rest=$PORTS_OPT
    while [ -n "$_rest" ]; do
        _item=${_rest%%,*}
        if [ "$_item" = "$_rest" ]; then
            _rest=''
        else
            _rest=${_rest#*,}
        fi
        _key=${_item%%=*}
        _val=${_item#*=}
        if [ "$_key" = "$_item" ]; then
            usage_error "--ports: expected name=<port>, got $_item"
        fi
        case $_val in
            '' | *[!0-9]*) usage_error "--ports: $_key needs a number" ;;
        esac
        if [ "$_val" -lt 1 ] || [ "$_val" -gt 65535 ]; then
            usage_error "--ports: $_key must be within 1-65535"
        fi
        case $_key in
            ui) PORT_UI=$_val ;;
            api) PORT_API=$_val ;;
            otlp_grpc) PORT_OTLP_GRPC=$_val ;;
            otlp_http) PORT_OTLP_HTTP=$_val ;;
            intake)
                if [ "$_val" != "$INTAKE_PORT" ] && [ "$PROJECT" = "$DEFAULT_PROJECT" ]; then
                    usage_error "--ports: the intake port is fixed at $INTAKE_PORT for" \
                        "the $DEFAULT_PROJECT project (the hook URL takes no" \
                        "variables); only a --project drill may move it"
                fi
                PORT_INTAKE=$_val
                ;;
            *) usage_error "--ports: unknown name $_key (ui, api, otlp_grpc, otlp_http)" ;;
        esac
    done
}

installed() {
    [ -f "$DH/compose/compose.yaml" ] && [ -f "$DH/compose/.env" ]
}

require_installed() {
    if ! installed; then
        die "$E_NOT_INSTALLED" "crew-dash is not installed in $DH" \
            "(run install, or pass --data-home)"
    fi
}

# ---------------------------------------------------------- docker bits

lock_file() {
    if [ -n "$REPO" ] && [ -f "$REPO/docker/images.lock" ]; then
        REPLY=$REPO/docker/images.lock
    elif [ -f "$DH/compose/images.lock" ]; then
        REPLY=$DH/compose/images.lock
    else
        die "$E_FAIL" "docker/images.lock not found (run from the checkout)"
    fi
}

# lock_ref <key>: image:tag@digest of a stack image; result in REPLY.
lock_ref() {
    lock_file
    REPLY=$(awk -v key="$1" '
        /^[^ #]/ { section = $1; inside = 0 }
        section == "stack:" && $0 ~ ("^  " key ":") { inside = 1; next }
        section == "stack:" && /^  [^ ]/ { inside = 0 }
        inside && $1 == "image:" { image = $2 }
        inside && $1 == "tag:" { tag = $2 }
        inside && $1 == "digest:" { digest = $2 }
        END {
            gsub(/"/, "", tag)
            if (image != "" && tag != "" && digest != "")
                print image ":" tag "@" digest
        }' "$REPLY")
    if [ -z "$REPLY" ]; then
        die "$E_FAIL" "images.lock has no stack entry for $1"
    fi
}

# published_ports <text>: the host ports in "docker ps --format {{.Ports}}"
# output, space-separated in order; result in REPLY. Entries are separated by
# commas or newlines; only published entries (with "->") count; the host side
# is the part after the last ":" before "->", so IPv6 forms such as
# [::1]:8501->8501/tcp work; Docker writes consecutive ports as a range
# (127.0.0.1:4317-4318->4317-4318/tcp), which is expanded port by port.
published_ports() {
    REPLY=''
    _pp_text=$(printf '%s\n' "$1" | tr ',' '\n')
    while IFS= read -r _pp_item; do
        case $_pp_item in
            *'->'*) ;;
            *) continue ;;
        esac
        _pp_spec=${_pp_item%%->*}
        _pp_spec=${_pp_spec##*:}
        _pp_first=${_pp_spec%%-*}
        _pp_last=${_pp_spec#*-}
        case $_pp_first in
            '' | *[!0-9]*) continue ;;
        esac
        case $_pp_last in
            '' | *[!0-9]*) continue ;;
        esac
        if [ "$_pp_last" -lt "$_pp_first" ] || [ "$_pp_last" -gt 65535 ]; then
            continue
        fi
        while [ "$_pp_first" -le "$_pp_last" ]; do
            REPLY="$REPLY${REPLY:+ }$_pp_first"
            _pp_first=$((_pp_first + 1))
        done
    done <<EOF
$_pp_text
EOF
}

# digest_ref <ref>: a ref that carries a digest, with the tag of its last path
# segment dropped (name:tag@sha256:... -> name@sha256:...); a registry
# host:port prefix is kept; a ref without a digest is returned unchanged.
# Docker Desktop's image store misses an image kept under its digest only (a
# pull by digest, a docker load) when asked for name:tag@digest, and finds it
# as name@digest, so every local lookup and docker run uses this form; pulls
# and messages keep the readable tag. Result in REPLY.
digest_ref() {
    case $1 in
        *@*)
            _dr_name=${1%%@*}
            _dr_digest=${1#*@}
            case ${_dr_name##*/} in
                *:*) _dr_name=${_dr_name%:*} ;;
            esac
            REPLY=$_dr_name@$_dr_digest
            ;;
        *) REPLY=$1 ;;
    esac
}

# compose_cmd <docker_do|docker_probe> <compose args...>
compose_cmd() {
    _cc_mode=$1
    shift
    set -- --env-file "$DH/compose/.env" "$@"
    if [ "$SELINUX" = 1 ]; then
        set -- --file "$DH/compose/compose.selinux.yaml" "$@"
    fi
    set -- compose --project-name "$PROJECT" --project-directory "$DH/compose" \
        --file "$DH/compose/compose.yaml" \
        --file "$DH/compose/compose.workspaces.yaml" "$@"
    "$_cc_mode" "$@"
}

# admin_run <image> <task args...>: the admin container before Compose files
# exist (install, upgrade): only the data home mounted, no network.
admin_run() {
    _ar_image=$1
    shift
    if [ "$SELINUX" = 1 ]; then
        set -- --security-opt label=disable "$_ar_image" "$@"
    else
        set -- "$_ar_image" "$@"
    fi
    docker_do run --rm --pull never --read-only --cap-drop ALL \
        --security-opt no-new-privileges:true --tmpfs /tmp --network none \
        --user "$SVC_UID:$SVC_GID" --env CREWDASH_HOME=/data \
        --mount "type=bind,source=$DH,target=/data" "$@"
}

docker_message() {
    case $PLATFORM in
        linux)
            say "Docker Engine is not reachable by this user. Start it with"
            say "  sudo systemctl start docker"
            say "and start it on boot with"
            say "  sudo systemctl enable docker.service containerd.service"
            say "To use docker without sudo, join the docker group:"
            say "  sudo groupadd docker; sudo usermod -aG docker \$USER; newgrp docker"
            say "Note: the docker group grants root-level privileges to the user."
            ;;
        wsl)
            say "Docker is not reachable in this WSL distribution. In Docker Desktop,"
            say "use the WSL 2 based engine and turn on Settings > Resources > WSL"
            say "integration for this distribution (remove any Docker Engine"
            say "installed inside WSL first)."
            ;;
        *)
            say "Docker Desktop is not running. Start it and wait until it reports"
            say "that the engine is running, then try again."
            ;;
    esac
}

version_ge() {
    # version_ge <have> <want>: numeric x.y.z comparison.
    _have=${1#v}
    _want=$2
    _i=1
    while [ "$_i" -le 3 ]; do
        _h=$(printf '%s' "$_have" | cut -d. -f"$_i" | sed 's/[^0-9].*//')
        _w=$(printf '%s' "$_want" | cut -d. -f"$_i")
        _h=${_h:-0}
        _w=${_w:-0}
        if [ "$_h" -gt "$_w" ]; then
            return 0
        fi
        if [ "$_h" -lt "$_w" ]; then
            return 1
        fi
        _i=$((_i + 1))
    done
    return 0
}

require_docker_cmd() {
    if ! command -v docker >/dev/null 2>&1; then
        case $PLATFORM in
            linux) say "Install Docker Engine with the Compose plugin for your distribution." ;;
            *) say "Install Docker Desktop and start it." ;;
        esac
        die "$E_DOCKER" "the docker command was not found"
    fi
}

require_docker() {
    require_docker_cmd
    if ! docker_probe info --format '{{.OSType}}|{{.Architecture}}|{{.MemTotal}}|{{.SecurityOptions}}'; then
        docker_message
        die "$E_DOCKER" "Docker is not reachable"
    fi
    DOCKER_INFO=$PROBE_OUT
}

require_compose() {
    if ! docker_probe compose version --short; then
        case $PLATFORM in
            linux) say "Install the Docker Compose plugin (package docker-compose-plugin)." ;;
            *) say "Update Docker Desktop: it ships Compose v2." ;;
        esac
        die "$E_DOCKER" "Docker Compose v2 is missing"
    fi
    if ! version_ge "$PROBE_OUT" "$COMPOSE_MIN_VERSION"; then
        die "$E_DOCKER" "Docker Compose $PROBE_OUT is older than $COMPOSE_MIN_VERSION;" \
            "update Docker (Desktop) or the Compose plugin"
    fi
}

# ------------------------------------------------------------- preflight

preflight() {
    step "preflight"
    if [ "$PORT_INTAKE" != "$INTAKE_PORT" ]; then
        plan_text "note: project $PROJECT publishes the intake on $PORT_INTAKE; Claude Code hooks post to $INTAKE_PORT and will not reach it"
        if [ "$DRY_RUN" = 0 ]; then
            say "note: project $PROJECT publishes the intake on $PORT_INTAKE; Claude" \
                "Code hooks post to $INTAKE_PORT and will not reach it"
        fi
    fi
    while IFS= read -r _ws; do
        if [ -n "$_ws" ] && [ ! -d "$_ws" ]; then
            die "$E_PREFLIGHT" "workspace $_ws does not exist (Docker would create it" \
                "as an empty folder); fix the path in --workspace"
        fi
    done <<EOF
$WORKSPACES
EOF
    if [ -n "$TRANSCRIPTS" ] && [ ! -d "$TRANSCRIPTS" ]; then
        die "$E_PREFLIGHT" "transcripts directory $TRANSCRIPTS does not exist;" \
            "fix --transcripts"
    fi
    require_docker_cmd
    docker_probe --version || true
    case $PROBE_OUT in
        *[Pp]odman*) say "warning: Podman is untested; Docker Engine or Docker Desktop is supported." ;;
    esac
    require_docker
    _os=${DOCKER_INFO%%|*}
    _rest=${DOCKER_INFO#*|}
    _arch=${_rest%%|*}
    _rest=${_rest#*|}
    _mem=${_rest%%|*}
    _secopts=${_rest#*|}
    if [ "$_os" != linux ]; then
        die "$E_PREFLIGHT" "Docker runs $_os containers; switch Docker Desktop to Linux" \
            "containers (the WSL 2 based engine on Windows)"
    fi
    case $_arch in
        x86_64 | amd64) ARCH=amd64 ;;
        aarch64 | arm64) ARCH=arm64 ;;
        *) die "$E_PREFLIGHT" "unsupported Docker architecture $_arch (amd64 or arm64)" ;;
    esac
    case $_mem in
        '' | *[!0-9]*) _mem=0 ;;
    esac
    if [ "$_mem" -lt "$MIN_MEMORY_BYTES" ]; then
        if [ "$PLATFORM" = linux ]; then
            die "$E_PREFLIGHT" "Docker reports $_mem bytes of memory; crew-dash needs" \
                "at least $MIN_MEMORY_BYTES bytes free for its containers"
        fi
        die "$E_PREFLIGHT" "Docker reports $_mem bytes of memory; give Docker Desktop" \
            "at least $MIN_MEMORY_BYTES bytes in Settings > Resources > Memory"
    fi
    case $_secopts in
        *rootless*) say "warning: rootless Docker is untested." ;;
    esac
    require_compose
    if [ "$SELINUX" = 1 ]; then
        plan_text "note: SELinux enforcing; compose.selinux.yaml is added and host files are never relabeled"
    fi
    if [ "$OFFLINE" = 1 ] && [ -z "$IMAGE_OPT" ] && [ -n "$REPO" ] \
        && [ ! -d "$REPO/.wheels/$ARCH" ]; then
        die "$E_PREFLIGHT" "--offline needs the pinned wheels in $REPO/.wheels/$ARCH/"
    fi
    lock_ref python_base
    # PROBE_IMAGE (name:tag@digest) is shown and pulled; PROBE_REF
    # (name@digest) is what docker looks up locally and runs.
    PROBE_IMAGE=$REPLY
    digest_ref "$PROBE_IMAGE"
    PROBE_REF=$REPLY
    PROBE_READY=1
    if ! docker_probe image inspect --format '{{.Id}}' "$PROBE_REF"; then
        if [ "$OFFLINE" = 1 ]; then
            die "$E_PREFLIGHT" "--offline: the base image $PROBE_IMAGE is not present;" \
                "run install online once or docker load it"
        fi
        if ! docker_do pull "$PROBE_IMAGE"; then
            die "$E_PREFLIGHT" "cannot pull $PROBE_IMAGE (check the network or proxy)"
        fi
        if [ "$DRY_RUN" = 1 ]; then
            PROBE_READY=0
            plan_text "note: the probe image is not present; port and mount probes skipped"
        fi
    fi
    docker_probe ps --filter "label=com.docker.compose.project=$PROJECT" \
        --format '{{.Ports}}' || true
    # The host ports the running project publishes itself are skipped; every
    # other port is probed, so a changed port that something else holds still
    # stops here with the port message instead of failing at "up".
    published_ports "$PROBE_OUT"
    _owned=$REPLY
    if [ -n "$_owned" ]; then
        plan_text "note: the $PROJECT stack is running; the ports it publishes are not probed"
    fi
    if [ "$PROBE_READY" = 1 ]; then
        for _port in "$PORT_UI" "$PORT_API" "$PORT_OTLP_GRPC" "$PORT_OTLP_HTTP" \
            "$PORT_INTAKE"; do
            case " $_owned " in
                *" $_port "*) continue ;;
            esac
            if ! docker_probe run --rm --pull never --read-only --cap-drop ALL \
                --security-opt no-new-privileges:true \
                -p "127.0.0.1:$_port:$_port" "$PROBE_REF" true; then
                die "$E_PREFLIGHT" "port $_port on 127.0.0.1 is in use: stop what uses" \
                    "it or pick another with --ports ui=,api=,otlp_grpc=,otlp_http=" \
                    "(the intake port $INTAKE_PORT is fixed for the $DEFAULT_PROJECT" \
                    "project)"
            fi
        done
    fi
    if [ "$PROBE_READY" = 1 ]; then
        _mounts=$WORKSPACES
        if [ -n "$TRANSCRIPTS" ]; then
            _mounts="$_mounts$TRANSCRIPTS$NL"
        fi
        while IFS= read -r _path; do
            if [ -z "$_path" ]; then
                continue
            fi
            if [ "$SELINUX" = 1 ]; then
                set -- --security-opt label=disable
            else
                set --
            fi
            if ! docker_probe run --rm --pull never --read-only --cap-drop ALL \
                --security-opt no-new-privileges:true "$@" \
                --user "$SVC_UID:$SVC_GID" \
                --mount "type=bind,source=$_path,target=/probe,readonly" \
                "$PROBE_REF" ls /probe; then
                mount_message "$_path"
                die "$E_PREFLIGHT" "Docker cannot mount $_path read-only for the services"
            fi
        done <<EOF
$_mounts
EOF
    fi
}

mount_message() {
    case $PLATFORM in
        macos) say "Share the folder with Docker Desktop: Settings > Resources > File sharing." ;;
        wsl) say "Keep the folder inside this WSL distribution or on a drive Docker Desktop shares." ;;
        *) say "Make $1 readable by UID $SVC_UID (the services run as you)." ;;
    esac
}

# ---------------------------------------------------------------- steps

make_data_home() {
    step "data home"
    plan_text "file: mkdir $DH (mode 0700)"
    plan_text "file: mkdir $DH/compose"
    if [ "$DRY_RUN" = 0 ]; then
        mkdir -p "$DH"
        chmod 700 "$DH"
        mkdir -p "$DH/compose"
    fi
    if [ -n "$REPO" ]; then
        plan_text "file: copy $REPO/docker/images.lock $DH/compose/images.lock"
        if [ "$DRY_RUN" = 0 ]; then
            cp "$REPO/docker/images.lock" "$DH/compose/images.lock"
        fi
    fi
}

# image_step: build or pull the app image; sets APP_IMAGE.
image_step() {
    step "app image"
    if [ -n "$IMAGE_OPT" ]; then
        # Pull by the ref as given; look it up locally (and run it) by digest
        # when it carries one (see digest_ref).
        digest_ref "$IMAGE_OPT"
        _image_ref=$REPLY
        if [ "$OFFLINE" = 1 ]; then
            if ! docker_probe image inspect --format '{{.Id}}' "$_image_ref"; then
                die "$E_PREFLIGHT" "--offline: $IMAGE_OPT is not present locally"
            fi
        elif ! docker_do pull "$IMAGE_OPT"; then
            die "$E_FAIL" "cannot pull $IMAGE_OPT"
        fi
        APP_IMAGE=$_image_ref
        if docker_probe image inspect --format '{{json .RepoDigests}}' "$_image_ref"; then
            _digest=$(printf '%s' "$PROBE_OUT" | sed -n 's/^\["\([^"]*\)".*/\1/p')
            if [ -n "$_digest" ]; then
                APP_IMAGE=$_digest
            fi
        fi
        return 0
    fi
    APP_IMAGE=$LOCAL_IMAGE
    if [ -z "$REPO" ]; then
        if docker_probe image inspect --format '{{.Id}}' "$LOCAL_IMAGE"; then
            plan_text "note: no checkout; keeping the existing $LOCAL_IMAGE"
            return 0
        fi
        die "$E_FAIL" "no checkout and no $LOCAL_IMAGE image: run install from the" \
            "checkout, or pass --image <ref>"
    fi
    if [ "$OFFLINE" = 1 ]; then
        set -- --network none
    else
        set --
    fi
    if ! docker_do build --file "$REPO/docker/Dockerfile" --tag "$LOCAL_IMAGE" "$@" \
        "$REPO"; then
        die "$E_FAIL" "the app image build failed (see the build output above)"
    fi
}

admin_steps() {
    step "admin: checks, render, secrets"
    _rc=0
    admin_run "$APP_IMAGE" admin checks || _rc=$?
    if [ "$_rc" -ne 0 ]; then
        die "$E_PREFLIGHT" "the in-container checks failed (see above)"
    fi
    render_step "$APP_IMAGE" || return 1
    admin_run "$APP_IMAGE" admin secrets || return 1
}

render_step() {
    _rs_image=$1
    set -- admin render --host-data-home "$DH" --uid "$SVC_UID" --gid "$SVC_GID" \
        --image "$_rs_image"
    while IFS= read -r _ws; do
        if [ -n "$_ws" ]; then
            set -- "$@" --workspace "$_ws"
        fi
    done <<EOF
$WORKSPACES
EOF
    if [ -n "$TRANSCRIPTS_OPT" ] || [ -n "$TRANSCRIPTS" ]; then
        set -- "$@" --transcripts "$TRANSCRIPTS"
    elif [ ! -f "$DH/crewdash.yaml" ]; then
        set -- "$@" --no-transcripts
    fi
    if [ -n "$PORTS_OPT" ]; then
        _rs_ports="ui=$PORT_UI,api=$PORT_API,otlp_grpc=$PORT_OTLP_GRPC,otlp_http=$PORT_OTLP_HTTP"
        if [ "$PROJECT" != "$DEFAULT_PROJECT" ]; then
            _rs_ports="$_rs_ports,intake=$PORT_INTAKE"
        fi
        set -- "$@" --ports "$_rs_ports"
    fi
    if [ "$PROJECT" != "$DEFAULT_PROJECT" ]; then
        set -- "$@" --project "$PROJECT"
    fi
    admin_run "$_rs_image" "$@"
}

pull_step() {
    if [ "$OFFLINE" = 1 ]; then
        plan_text "note: --offline; docker compose pull skipped"
        return 0
    fi
    step "pull the pinned stack images"
    if ! compose_cmd docker_do pull collector clickhouse; then
        die "$E_FAIL" "docker compose pull failed (check the network or proxy)"
    fi
}

migrate_step() {
    step "migrate"
    compose_cmd docker_do up -d --wait clickhouse || return 1
    compose_cmd docker_do run --rm migrate || return 1
}

up_step() {
    step "start the stack"
    compose_cmd docker_do up -d --wait
}

self_install() {
    step "install the crewdash command"
    plan_text "file: install crewdash command into $DH/bin"
    if [ "$DRY_RUN" = 1 ]; then
        return 0
    fi
    mkdir -p "$DH/bin"
    if [ -f "$DH/bin/crewdash" ] && cmp -s "$SCRIPT_FILE" "$DH/bin/crewdash"; then
        return 0
    fi
    cp "$SCRIPT_FILE" "$DH/bin/crewdash.tmp"
    chmod 755 "$DH/bin/crewdash.tmp"
    mv -f "$DH/bin/crewdash.tmp" "$DH/bin/crewdash"
}

next_steps() {
    if [ "$DRY_RUN" = 1 ]; then
        printf '%s\n' "plan: end"
        return 0
    fi
    cat <<EOF
crew-dash is running.
  Dashboard: http://127.0.0.1:$PORT_UI/
  API:       http://127.0.0.1:$PORT_API/v1/health

Put the crewdash command on PATH (this script never edits shell profiles):
  export PATH="$DH/bin:\$PATH"

Next steps:
  Per-session collection:  crewdash claude -- <claude arguments>
  Every session:           claude plugin marketplace add GSA/crewdash
EOF
    if [ -n "$REPO" ]; then
        # The GitHub form works once the repository is published; a clone
        # serves the same marketplace from its own folder.
        cat <<EOF
                           (or, from this clone before it is published:
                            claude plugin marketplace add $REPO)
EOF
    fi
    cat <<EOF
                           claude plugin install crewdash-hooks@crew-dash
                           and copy the variables in $DH/claude.env into the
                           env block of ~/.claude/settings.json
  Health:                  crewdash status; crewdash doctor
EOF
}

# -------------------------------------------------------------- commands

cmd_install() {
    preflight
    make_data_home
    image_step
    admin_steps || die "$E_FAIL" "the admin step failed (see above)"
    pull_step
    if ! migrate_step; then
        die "$E_MIGRATE" "the store migration failed; see: crewdash logs migrate"
    fi
    if ! up_step; then
        die "$E_HEALTH" "services were not healthy in time; see: crewdash status," \
            "crewdash logs <service>"
    fi
    self_install
    next_steps
}

rollback() {
    _rb_prev=$1
    say "crewdash: rolling back to $_rb_prev"
    if [ "$_rb_prev" = "$LOCAL_IMAGE" ]; then
        docker_do image tag "$ROLLBACK_IMAGE" "$LOCAL_IMAGE" || return 1
    fi
    render_step "$_rb_prev" || return 1
    compose_cmd docker_do run --rm -T admin restore || return 1
    compose_cmd docker_do up -d --wait || return 1
}

cmd_upgrade() {
    require_installed
    preflight
    env_value CREWDASH_IMAGE "$LOCAL_IMAGE"
    _prev=$REPLY
    step "back up before the upgrade"
    if ! compose_cmd docker_do run --rm -T admin backup; then
        die "$E_FAIL" "the backup failed; nothing was changed"
    fi
    if ! docker_do image tag "$_prev" "$ROLLBACK_IMAGE"; then
        die "$E_FAIL" "cannot tag the rollback image from $_prev"
    fi
    make_data_home
    image_step
    _failed=''
    if ! render_step "$APP_IMAGE" || ! admin_run "$APP_IMAGE" admin secrets; then
        _failed=render
    elif ! migrate_step; then
        _failed=migrate
    elif ! up_step; then
        _failed=up
    fi
    if [ -n "$_failed" ]; then
        if ! rollback "$_prev"; then
            die "$E_ROLLBACK" "the rollback failed; restore manually from $DH/backups"
        fi
        if [ "$_failed" = up ]; then
            die "$E_HEALTH" "the upgraded stack was not healthy; rolled back to $_prev"
        fi
        die "$E_MIGRATE" "the upgrade failed at $_failed; rolled back to $_prev"
    fi
    self_install
    next_steps
}

# purge_stop <started>: remove the store container the purge started for its
# backup (1), or leave a store that was already running alone (0).
purge_stop() {
    if [ "$1" = 1 ]; then
        say "stopping the store started for the backup"
        compose_cmd docker_do rm --stop --force clickhouse || true
    fi
}

cmd_uninstall() {
    require_installed
    require_docker
    if [ "$PURGE" = 0 ]; then
        step "stop and remove the services"
        compose_cmd docker_do down --remove-orphans || die "$E_FAIL" "docker compose down failed"
        if [ "$DRY_RUN" = 0 ]; then
            say "Services removed. Kept: the data home $DH and the volumes $VOLUMES."
        fi
        plan_text "plan: end"
        return 0
    fi
    step "back up before purging"
    # Whether the store already runs: what the purge starts, an abort stops.
    docker_probe ps --filter "label=com.docker.compose.project=$PROJECT" \
        --filter label=com.docker.compose.service=clickhouse \
        --format '{{.Names}}' || true
    _started=0
    if [ -z "$PROBE_OUT" ]; then
        _started=1
    fi
    if ! compose_cmd docker_do up -d --wait clickhouse; then
        purge_stop "$_started"
        die "$E_FAIL" "cannot start the store for the backup"
    fi
    if ! compose_cmd docker_do run --rm -T admin backup; then
        purge_stop "$_started"
        die "$E_FAIL" "the backup failed; nothing was removed"
    fi
    if [ "$YES" = 1 ]; then
        plan_text "confirm: skipped by the yes option"
        if [ "$DRY_RUN" = 0 ]; then
            say "--yes: deleting $DH and the volumes $VOLUMES without asking"
        fi
    elif [ "$DRY_RUN" = 1 ]; then
        plan_text "confirm: type yes to delete $DH and the volumes $VOLUMES"
    else
        printf 'Type yes to delete %s and the volumes %s: ' "$DH" "$VOLUMES" >&2
        _answer=''
        read -r _answer || true
        if [ "$_answer" != yes ]; then
            purge_stop "$_started"
            die "$E_ABORTED" "aborted; nothing was removed"
        fi
    fi
    compose_cmd docker_do down --volumes --remove-orphans || die "$E_FAIL" "docker compose down failed"
    _stamp=$(date -u +%Y%m%dT%H%M%SZ)
    ph_add "$_stamp" '<STAMP>'
    ph_sort
    plan_text "file: move $DH/backups $DH.backups-$_stamp"
    plan_text "file: remove $DH"
    if [ "$DRY_RUN" = 0 ]; then
        if [ ! -f "$DH/compose/compose.yaml" ]; then
            die "$E_FAIL" "refusing to remove $DH: it does not look like a data home"
        fi
        if [ -d "$DH/backups" ]; then
            mv "$DH/backups" "$DH.backups-$_stamp"
            say "Backups kept at $DH.backups-$_stamp"
        fi
        rm -rf "$DH"
        say "Removed $DH and the named volumes."
    fi
    plan_text "plan: end"
}

cmd_compose() {
    require_installed
    require_docker
    _rc=0
    case $COMMAND in
        up)
            compose_cmd docker_do up -d --wait || _rc=$?
            if [ "$_rc" -ne 0 ]; then
                die "$E_HEALTH" "services were not healthy in time; see: crewdash status"
            fi
            ;;
        down) compose_cmd docker_do down || die "$E_FAIL" "docker compose down failed" ;;
        logs)
            if [ -n "$EXTRA" ]; then
                compose_cmd docker_do logs "$EXTRA" || _rc=$?
            else
                compose_cmd docker_do logs || _rc=$?
            fi
            if [ "$_rc" -ne 0 ]; then
                exit "$E_FAIL"
            fi
            ;;
    esac
}

json_escape() {
    REPLY=$(printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g')
}

cmd_status() {
    require_installed
    require_docker
    if [ "$JSON" = 0 ]; then
        compose_cmd docker_do ps || die "$E_FAIL" "docker compose ps failed"
    fi
    if [ "$DRY_RUN" = 1 ]; then
        plan_cmd docker ps --all --filter "label=com.docker.compose.project=$PROJECT" \
            --format '{{.Names}}|{{.State}}|{{.Status}}'
        return 0
    fi
    _rows=$(docker ps --all --filter "label=com.docker.compose.project=$PROJECT" \
        --format '{{.Names}}|{{.State}}|{{.Status}}' 2>/dev/null) \
        || die "$E_DOCKER" "docker ps failed"
    _healthy=true
    _items=''
    for _svc in $LONG_RUNNING; do
        _row=$(printf '%s\n' "$_rows" | grep "^$PROJECT-$_svc-[0-9]*|" | head -n 1 || true)
        _state=missing
        _status=''
        if [ -n "$_row" ]; then
            _rest=${_row#*|}
            _state=${_rest%%|*}
            _status=${_rest#*|}
        fi
        case "$_state:$_status" in
            running:*unhealthy* | running:*starting*) _healthy=false ;;
            running:*) ;;
            *) _healthy=false ;;
        esac
        json_escape "$_status"
        _items="$_items${_items:+,}{\"service\":\"$_svc\",\"state\":\"$_state\",\"status\":\"$REPLY\"}"
    done
    if [ "$JSON" = 1 ]; then
        printf '{"project":"%s","healthy":%s,"services":[%s]}\n' "$PROJECT" "$_healthy" "$_items"
    elif [ "$_healthy" = true ]; then
        say "all services healthy"
    else
        say "some services are not healthy; see: crewdash logs <service>"
    fi
    if [ "$_healthy" != true ]; then
        exit "$E_HEALTH"
    fi
}

# det06_table <name> <docker args...>: one container's TCP table into the
# DET-06 evidence folder (printed only in a dry run).
det06_table() {
    _dt_name=$1
    shift
    if [ "$DRY_RUN" = 1 ]; then
        plan_cmd docker "$@"
        return 0
    fi
    docker "$@" >"$DH/logs/det06/$_dt_name.tcp" 2>/dev/null </dev/null || true
}

# det06_collect: the evidence admin doctor's DET-06 check reads from
# <data home>/logs/det06/ (crewdash.admin.det06): the host's listening TCP
# sockets, and /proc/net/tcp and tcp6 of each edge container. The collector
# image has no shell, so its table is read from a throwaway app-image
# container that joins its network namespace.
det06_collect() {
    _dc_dir=$DH/logs/det06
    if [ "$DRY_RUN" = 0 ]; then
        mkdir -p "$_dc_dir"
        rm -f "$_dc_dir/host-listeners.lsof" "$_dc_dir/host-listeners.ss" \
            "$_dc_dir/api.tcp" "$_dc_dir/ui.tcp" "$_dc_dir/intake.tcp" \
            "$_dc_dir/collector.tcp"
    fi
    case $PLATFORM in
        macos)
            plan_text "host: lsof -nP -iTCP -sTCP:LISTEN > $_dc_dir/host-listeners.lsof"
            if [ "$DRY_RUN" = 0 ] && command -v lsof >/dev/null 2>&1; then
                lsof -nP -iTCP -sTCP:LISTEN >"$_dc_dir/host-listeners.lsof" 2>/dev/null \
                    || true
            fi
            ;;
        *)
            plan_text "host: ss -ltnH > $_dc_dir/host-listeners.ss"
            if [ "$DRY_RUN" = 0 ] && command -v ss >/dev/null 2>&1; then
                ss -ltnH >"$_dc_dir/host-listeners.ss" 2>/dev/null || true
            fi
            ;;
    esac
    for _dc_service in api ui intake; do
        det06_table "$_dc_service" exec "$PROJECT-$_dc_service-1" \
            cat /proc/net/tcp /proc/net/tcp6
    done
    env_value CREWDASH_IMAGE "$LOCAL_IMAGE"
    det06_table collector run --rm --pull never --read-only --cap-drop ALL \
        --security-opt no-new-privileges:true \
        --network "container:$PROJECT-collector-1" --entrypoint sh "$REPLY" \
        -c 'cat /proc/net/tcp /proc/net/tcp6'
}

cmd_admin() {
    require_installed
    require_docker
    case $COMMAND in
        doctor)
            _curl=no
            if command -v curl >/dev/null 2>&1; then
                _curl=yes
            fi
            det06_collect
            set -- doctor --host-curl "$_curl" --det06-dir /data/logs/det06 \
                --published-ports "$PORT_UI,$PORT_API,$PORT_OTLP_GRPC,$PORT_OTLP_HTTP,$PORT_INTAKE"
            if [ "$JSON" = 1 ]; then
                set -- "$@" --json
            fi
            _allowed="0 11"
            ;;
        backfill | backup)
            set -- "$COMMAND"
            _allowed=0
            ;;
        client-token)
            set -- client-token "$CT_SUB"
            if [ -n "$CT_NAME" ]; then
                set -- "$@" --name "$CT_NAME"
            fi
            if [ -n "$CT_SCOPE" ]; then
                set -- "$@" --scope "$CT_SCOPE"
            fi
            _allowed="0 2"
            ;;
        restore)
            set -- restore
            if [ -n "$EXTRA" ]; then
                set -- restore "$EXTRA"
            fi
            _allowed=0
            ;;
        audit)
            set -- audit-verify
            _allowed="0 10"
            ;;
    esac
    _rc=0
    if [ "$COMMAND" = backfill ]; then
        # Backfill re-reads the transcripts, which reach the ingest container
        # alone (Data handling): run the task as a one-shot of the ingest
        # service, with its workspace, transcripts, spool, watermark, and
        # secret mounts, instead of the admin service.
        compose_cmd docker_do run --rm --no-deps -T --entrypoint crewdash-svc \
            ingest admin backfill || _rc=$?
    else
        compose_cmd docker_do run --rm -T admin "$@" || _rc=$?
    fi
    for _ok in $_allowed; do
        if [ "$_rc" = "$_ok" ]; then
            exit "$_rc"
        fi
    done
    die "$E_FAIL" "admin $1 failed (exit $_rc)"
}

check_attr() {
    case $2 in
        *[!A-Za-z0-9._:/-]* | '') usage_error "$1 may hold letters, digits, and . _ : / - only" ;;
    esac
}

cmd_claude() {
    if [ ! -f "$DH/claude.env" ]; then
        die "$E_NOT_INSTALLED" "crew-dash is not installed in $DH (no claude.env)"
    fi
    while IFS= read -r _line || [ -n "$_line" ]; do
        case $_line in
            '' | '#'*) continue ;;
            'unset '*)
                _name=${_line#unset }
                case $_name in
                    *[!A-Z0-9_]* | '') die "$E_FAIL" "claude.env: bad line: $_line" ;;
                esac
                unset "$_name"
                ;;
            *=*)
                _name=${_line%%=*}
                case $_name in
                    *[!A-Z0-9_]* | '') die "$E_FAIL" "claude.env: bad line: $_line" ;;
                esac
                export "$_line"
                ;;
            *) die "$E_FAIL" "claude.env: bad line: $_line" ;;
        esac
    done <"$DH/claude.env"
    if [ -n "$WORKFLOW" ]; then
        # --workflow names a folder under runs/, and so may --run with it.
        check_name --workflow "$WORKFLOW"
        if [ -n "$RUN_ID" ]; then
            check_name --run "$RUN_ID"
        fi
    elif [ -n "$RUN_ID" ]; then
        check_attr --run "$RUN_ID"
    fi
    # The session tag: CREW_SESSION_TAG for the session's processes (crewdash
    # run open inherits it and writes the claim) and crew.session.tag in the
    # OTel resource, so ingest can match the session's records to the claim.
    new_session_tag
    _tag=$REPLY
    CREW_SESSION_TAG=$_tag
    export CREW_SESSION_TAG
    ph_add "$_tag" '<session-tag>'
    ph_sort
    plan_text "env: CREW_SESSION_TAG=$_tag"
    # --workflow opens the run in the current folder, or joins its open run,
    # and claims it for this session, so the dashboard shows the workflow
    # from the session's first event (claude_run).
    if [ -n "$WORKFLOW" ]; then
        TAG=$_tag
        RUN_SLUG=$WORKFLOW
        RUN_RUNID=$RUN_ID
        locate_project
        claude_run
        RUN_ID=$RUN_RUNID
        # The declared run, for the agent: log with runlog event --run-dir
        # "$CREW_RUN_DIR" and close with run close, instead of opening another.
        CREW_WORKFLOW=$RUN_SLUG
        CREW_RUN_ID=$RUN_RUNID
        CREW_RUN_DIR=$PROJECT_DIR/runs/$RUN_SLUG/$RUN_RUNID
        export CREW_WORKFLOW CREW_RUN_ID CREW_RUN_DIR
        plan_text "env: CREW_WORKFLOW=$CREW_WORKFLOW"
        plan_text "env: CREW_RUN_ID=$CREW_RUN_ID"
        plan_text "env: CREW_RUN_DIR=$CREW_RUN_DIR"
    else
        # Not inherited from an outer session: they would name its run.
        unset CREW_WORKFLOW CREW_RUN_ID CREW_RUN_DIR
    fi
    _attrs=''
    if [ -n "$RUN_ID" ]; then
        _attrs="crew.run.id=$RUN_ID"
    fi
    if [ -n "$WORKFLOW" ]; then
        _attrs="${_attrs:+$_attrs,}crew.workflow=$WORKFLOW"
    fi
    _attrs="${_attrs:+$_attrs,}crew.session.tag=$_tag"
    OTEL_RESOURCE_ATTRIBUTES="${OTEL_RESOURCE_ATTRIBUTES:+$OTEL_RESOURCE_ATTRIBUTES,}$_attrs"
    export OTEL_RESOURCE_ATTRIBUTES
    plan_text "env: OTEL_RESOURCE_ATTRIBUTES=$_attrs"
    # The plugin-directory flag is unverified.
    set -- claude --plugin-dir "$DH/plugin/crewdash-hooks" "$@"
    if [ "$DRY_RUN" = 1 ]; then
        _shown=''
        for _arg in "$@"; do
            placeholders "$_arg"
            _shown="${_shown:+$_shown }$REPLY"
        done
        printf 'exec: %s\n' "$_shown"
        return 0
    fi
    if ! command -v claude >/dev/null 2>&1; then
        die "$E_FAIL" "claude is not on PATH (install Claude Code first)"
    fi
    exec "$@"
}

# ------------------------------------------------- declared runs (host only)

# new_session_tag: 16 lowercase hex characters from /dev/urandom; result in
# REPLY. No weaker fallback: a tag must not be guessable.
new_session_tag() {
    REPLY=$(od -A n -N 8 -t x1 /dev/urandom 2>/dev/null | LC_ALL=C tr -d ' \t\n')
    case $REPLY in
        *[!0-9a-f]* | '') REPLY='' ;;
    esac
    if [ "${#REPLY}" -ne 16 ]; then
        die "$E_FAIL" "cannot read a session tag from /dev/urandom"
    fi
}

# session_tag: CREW_SESSION_TAG when it is a well-formed tag, else empty (a
# malformed one is reported and ignored); result in REPLY.
session_tag() {
    REPLY=${CREW_SESSION_TAG:-}
    if [ -z "$REPLY" ]; then
        return 0
    fi
    case $REPLY in
        *[!0-9a-f]*) REPLY='' ;;
    esac
    if [ "${#REPLY}" -ne 16 ]; then
        say "warning: CREW_SESSION_TAG is not 16 lowercase hex characters; ignored" \
            "(no session is attributed)"
        REPLY=''
    fi
}

# utc_stamp: the ledger time stamp (a <ts> placeholder in a dry run); result
# in REPLY.
utc_stamp() {
    if [ "$DRY_RUN" = 1 ]; then
        REPLY='<ts>'
    else
        REPLY=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    fi
}

# in_words <word> <words>: whether <word> is one of the space-separated words.
in_words() {
    case " $2 " in
        *" $1 "*) return 0 ;;
    esac
    return 1
}

# check_name <what> <value>: a slug or run id: the launcher's attribute
# characters, and no . or .. path part (it names a folder under runs/).
check_name() {
    check_attr "$1" "$2"
    case "/$2/" in
        */./* | */../*) usage_error "$1 may not hold a . or .. path part" ;;
    esac
}

# check_text <option> <value>: one line of text for a ledger field.
check_text() {
    case $2 in
        *"$NL"* | *"$TAB"* | *"$CR"*)
            usage_error "$1: text with a newline, tab, or carriage return is not supported"
            ;;
    esac
}

# ledger_has_event <file> <event>: whether a line of the ledger carries it.
ledger_has_event() {
    [ -f "$1" ] && grep -Eq "\"event\"[[:space:]]*:[[:space:]]*\"$2\"" "$1"
}

# ledger_append <file> <line>: append one JSON line (after a newline when the
# last line lacks one); printed only in a dry run.
ledger_append() {
    plan_text "file: append $1 $2"
    if [ "$DRY_RUN" = 1 ]; then
        return 0
    fi
    if [ -s "$1" ] && [ -n "$(tail -c 1 "$1")" ]; then
        printf '\n' >>"$1"
    fi
    printf '%s\n' "$2" >>"$1"
}

# workspace_roots: the workspace_roots list of <data home>/crewdash.yaml (a
# block list or an inline [..] list, quoted or not, a leading ~ expanded), one
# per line; result in REPLY. Paths with a newline, tab, or comma are refused
# by the options, so a comma splits an inline list.
workspace_roots() {
    REPLY=$(awk '
        function unquote(s) {
            sub(/^[ \t]+/, "", s)
            sub(/[ \t]+$/, "", s)
            if (s ~ /^".*"$/) {
                s = substr(s, 2, length(s) - 2)
                gsub(/\\"/, "\"", s)
            } else if (s ~ /^\047.*\047$/) {
                s = substr(s, 2, length(s) - 2)
                gsub(/\047\047/, "\047", s)
            }
            return s
        }
        /^workspace_roots:/ {
            inside = 1
            rest = substr($0, 17)
            sub(/^[ \t]+/, "", rest)
            if (rest ~ /^\[/) {
                sub(/^\[/, "", rest)
                sub(/\][ \t]*(#.*)?$/, "", rest)
                n = split(rest, items, ",")
                for (i = 1; i <= n; i++) {
                    item = unquote(items[i])
                    if (item != "") print item
                }
                inside = 0
            }
            next
        }
        inside && /^[ \t]*-[ \t]/ {
            item = $0
            sub(/^[ \t]*-[ \t]+/, "", item)
            item = unquote(item)
            if (item != "") print item
            next
        }
        inside && /^[ \t]*(#.*)?$/ { next }
        inside { inside = 0 }
    ' "$DH/crewdash.yaml")
    _wr_out=''
    while IFS= read -r _wr_root; do
        case $_wr_root in
            '') continue ;;
            '~') _wr_root=${HOME:-} ;;
            '~/'*) _wr_root=${HOME:-}/${_wr_root#\~/} ;;
        esac
        _wr_out="$_wr_out$_wr_root$NL"
    done <<EOF
$REPLY
EOF
    REPLY=$_wr_out
}

# locate_project [<dir>]: the project folder (the current one by default):
# PROJECT_DIR (physical path) and RUN_PROJECT, as crewdash.ingest.discovery
# names crew.project: the folder relative to the workspace root that holds it,
# with / separators (the root's own name when the folder is the root). A
# folder under no root is named after itself (characters other than letters,
# digits, and . _ - become _, a leading . too), and MIRROR_DIR names its
# mirror <data home>/spool/runs/<name>, the copy of its ledgers ingest reads.
locate_project() {
    PROJECT_DIR=${1:-$(pwd -P)}
    RUN_PROJECT=''
    MIRROR_DIR=''
    REPLY=''
    if [ -f "$DH/crewdash.yaml" ]; then
        workspace_roots
    fi
    _lp_roots=$REPLY
    while IFS= read -r _lp_root; do
        if [ -z "$_lp_root" ] || [ -n "$RUN_PROJECT" ]; then
            continue
        fi
        # Physical, like the current folder, when the root exists.
        abspath "${_lp_root%/}"
        _lp_root=${REPLY%/}
        if [ "$PROJECT_DIR" = "$_lp_root" ]; then
            RUN_PROJECT=$(basename -- "$_lp_root")
        else
            case $PROJECT_DIR in
                "$_lp_root"/*) RUN_PROJECT=${PROJECT_DIR#"$_lp_root"/} ;;
            esac
        fi
    done <<EOF
$_lp_roots
EOF
    if [ -z "$RUN_PROJECT" ]; then
        RUN_PROJECT=$(basename -- "$PROJECT_DIR" | LC_ALL=C tr -c 'A-Za-z0-9._\n-' '_')
        case $RUN_PROJECT in
            .*) RUN_PROJECT=_${RUN_PROJECT#.} ;;
        esac
        MIRROR_DIR=$DH/spool/runs/$RUN_PROJECT
        ph_add "$MIRROR_DIR" '<MIRROR_DIR>'
    fi
    ph_add "$PROJECT_DIR" '<PROJECT_DIR>'
    ph_sort
}

# mirror_sync <rel>: when the project is outside every workspace root
# (MIRROR_DIR set), bring the mirror of its ledger <rel> (runs/<slug>/<id>/
# events.jsonl) up to date: append the bytes the project's ledger holds beyond
# the mirror's length, so lines a workflow wrote itself are carried too. A
# mirror longer than the ledger (an edited ledger) is left alone.
mirror_sync() {
    if [ -z "$MIRROR_DIR" ]; then
        return 0
    fi
    if uploads_on; then
        upload_ledger "$1"
        return 0
    fi
    _ms_src=$PROJECT_DIR/$1
    _ms_dst=$MIRROR_DIR/$1
    plan_text "file: mirror $_ms_src to $_ms_dst"
    if [ "$DRY_RUN" = 1 ] || [ ! -f "$_ms_src" ]; then
        return 0
    fi
    mkdir -p "$DH/spool/runs"
    chmod 700 "$DH/spool/runs"
    mkdir -p "$(dirname -- "$_ms_dst")"
    _ms_have=0
    if [ -f "$_ms_dst" ]; then
        _ms_have=$(wc -c <"$_ms_dst" | tr -d ' ')
    fi
    _ms_want=$(wc -c <"$_ms_src" | tr -d ' ')
    if [ "$_ms_want" -gt "$_ms_have" ]; then
        tail -c +"$((_ms_have + 1))" "$_ms_src" >>"$_ms_dst"
    elif [ "$_ms_want" -lt "$_ms_have" ]; then
        say "warning: $_ms_dst is longer than $_ms_src (was the ledger edited?);" \
            "the mirror is left as it is"
    fi
}

# write_claim <tag> <opened_at> <closed_at json> <status>: the claim file
# spool/claims/<tag>.json (written whole, then renamed into place) that names
# the run the session declared; needs RUN_PROJECT, PROJECT_DIR, RUN_SLUG,
# and RUN_RUNID.
write_claim() {
    _wc_dir=$DH/spool/claims
    _wc_file=$_wc_dir/$1.json
    json_escape "$RUN_PROJECT"
    _wc_project=$REPLY
    json_escape "$PROJECT_DIR"
    _wc_project_dir=$REPLY
    _wc_doc="{\"schema_version\":1,\"session_tag\":\"$1\",\"project\":\"$_wc_project\",\"project_dir\":\"$_wc_project_dir\",\"workflow\":\"$RUN_SLUG\",\"run_id\":\"$RUN_RUNID\",\"opened_at\":\"$2\",\"closed_at\":$3,\"status\":\"$4\"}"
    plan_text "file: write $_wc_file"
    if [ "$DRY_RUN" = 1 ]; then
        return 0
    fi
    mkdir -p "$_wc_dir"
    chmod 700 "$_wc_dir"
    printf '%s\n' "$_wc_doc" >"$_wc_file.tmp"
    mv -f "$_wc_file.tmp" "$_wc_file"
    if [ -n "$MIRROR_DIR" ] && uploads_on; then
        upload_claim "$1" "$_wc_file"
    fi
}

# open_run_ledger: create runs/<slug>/<id>/ (the id <UTC date>-N when none was
# given), append run_start, mirror the ledger, and, with a session tag, write
# the claim; refused when the run already holds a run_start line.
open_run_ledger() {
    _ro_runs=$PROJECT_DIR/runs/$RUN_SLUG
    if [ -z "$RUN_RUNID" ]; then
        # <UTC date>-N, N one more than the day's folders in runs/<slug>/.
        _ro_date=$(date -u +%Y-%m-%d)
        _ro_n=1
        for _ro_dir in "$_ro_runs/$_ro_date"-*; do
            if [ -d "$_ro_dir" ]; then
                _ro_n=$((_ro_n + 1))
            fi
        done
        RUN_RUNID=$_ro_date-$_ro_n
    fi
    _ro_run_dir=$_ro_runs/$RUN_RUNID
    _ro_ledger=$_ro_run_dir/events.jsonl
    if ledger_has_event "$_ro_ledger" run_start; then
        die "$E_REFUSED" "run already open: $_ro_ledger holds a run_start line" \
            "(close it with: crewdash run close $RUN_SLUG $RUN_RUNID, or pick another id)"
    fi
    utc_stamp
    _ro_ts=$REPLY
    _ro_line="{\"ts\":\"$_ro_ts\",\"level\":\"info\",\"step\":\"run\",\"event\":\"run_start\",\"message\":\"$RUN_SLUG run $RUN_RUNID opened\",\"detail\":{\"declared_by\":\"crewdash run open\",\"session_tag\":\"$TAG\"}}"
    plan_text "file: mkdir $_ro_run_dir/data"
    if [ "$DRY_RUN" = 0 ]; then
        mkdir -p "$_ro_run_dir/data"
    fi
    ledger_append "$_ro_ledger" "$_ro_line"
    mirror_sync "runs/$RUN_SLUG/$RUN_RUNID/events.jsonl"
    if [ -n "$TAG" ]; then
        write_claim "$TAG" "$_ro_ts" null running
    fi
}

run_open() {
    # Inside a crewdash claude --workflow session, run open <slug> from the
    # same folder names the run the launcher declared: nothing more to open.
    if [ -z "$RUN_RUNID" ] && [ -n "${CREW_RUN_ID:-}" ] \
        && [ "${CREW_WORKFLOW:-}" = "$RUN_SLUG" ] \
        && [ "${CREW_RUN_DIR:-}" = "$PROJECT_DIR/runs/$RUN_SLUG/$CREW_RUN_ID" ]; then
        plan_text "run: already open $RUN_SLUG/$CREW_RUN_ID in $PROJECT_DIR"
        if [ "$DRY_RUN" = 1 ]; then
            plan_text "plan: end"
            return 0
        fi
        printf 'run %s/%s is already open for this session (crewdash claude --workflow); log to %s\n' \
            "$RUN_SLUG" "$CREW_RUN_ID" "$CREW_RUN_DIR"
        return 0
    fi
    open_run_ledger
    if [ "$DRY_RUN" = 1 ]; then
        plan_text "plan: end"
        return 0
    fi
    _ro_msg="run $RUN_SLUG/$RUN_RUNID opened in $PROJECT_DIR (ledger runs/$RUN_SLUG/$RUN_RUNID/events.jsonl)"
    if [ -n "$MIRROR_DIR" ]; then
        if uploads_on; then
            _ro_msg="$_ro_msg; the folder is under no workspace root, so the ledger uploads to $CLIENT_SERVER"
        else
            _ro_msg="$_ro_msg; the folder is under no workspace root, so the ledger is mirrored to $MIRROR_DIR"
        fi
    fi
    if [ -z "$TAG" ]; then
        _ro_msg="$_ro_msg; not inside a crewdash claude session, so no session is attributed"
    fi
    printf '%s\n' "$_ro_msg"
}

# newest_open_run: the id of RUN_SLUG's open run in the project (a run_start
# line and no run_end line) whose run_start is the latest; '' when none;
# result in REPLY.
newest_open_run() {
    _no_list=''
    for _no_ledger in "$PROJECT_DIR/runs/$RUN_SLUG"/*/events.jsonl; do
        if [ ! -f "$_no_ledger" ] || ledger_has_event "$_no_ledger" run_end \
            || ! ledger_has_event "$_no_ledger" run_start; then
            continue
        fi
        _no_ts=$(grep -E '"event"[[:space:]]*:[[:space:]]*"run_start"' "$_no_ledger" \
            | head -n 1 | sed -n 's/.*"ts"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
        _no_id=$(basename -- "$(dirname -- "$_no_ledger")")
        _no_list="$_no_list$_no_ts$TAB$_no_id$NL"
    done
    REPLY=$(printf '%s' "$_no_list" | LC_ALL=C sort | tail -n 1 | cut -f 2)
}

# claude_run: the run claude --workflow attributes the session to, in the
# project folder: with --run, that run (opened when its ledger has no
# run_start line, refused when it has a run_end line); without, the newest
# open run of the workflow, else a new one. A joined run gets the session's
# claim and an up-to-date mirror; nothing is appended to its ledger.
claude_run() {
    _cr_how=joined
    if [ -n "$RUN_RUNID" ]; then
        _cr_ledger=$PROJECT_DIR/runs/$RUN_SLUG/$RUN_RUNID/events.jsonl
        if ledger_has_event "$_cr_ledger" run_end; then
            die "$E_REFUSED" "run $RUN_SLUG/$RUN_RUNID is closed ($_cr_ledger holds a" \
                "run_end line); omit --run to join or open another run"
        fi
        if ! ledger_has_event "$_cr_ledger" run_start; then
            _cr_how=opened
        fi
    else
        newest_open_run
        RUN_RUNID=$REPLY
        if [ -z "$RUN_RUNID" ]; then
            _cr_how=opened
        fi
    fi
    if [ "$_cr_how" = opened ]; then
        open_run_ledger
    else
        mirror_sync "runs/$RUN_SLUG/$RUN_RUNID/events.jsonl"
        utc_stamp
        write_claim "$TAG" "$REPLY" null running
    fi
    if [ "$DRY_RUN" = 1 ]; then
        plan_text "run: $_cr_how $RUN_SLUG/$RUN_RUNID in $PROJECT_DIR"
    else
        say "crewdash: run $RUN_SLUG/$RUN_RUNID $_cr_how in $PROJECT_DIR" \
            "(close it with: crewdash run close $RUN_SLUG $RUN_RUNID)"
    fi
}

run_close() {
    _rc_status=${STATUS_OPT:-complete}
    _rc_ledger=$PROJECT_DIR/runs/$RUN_SLUG/$RUN_RUNID/events.jsonl
    if [ ! -f "$_rc_ledger" ]; then
        die "$E_REFUSED" "no ledger at $_rc_ledger (open the run first:" \
            "crewdash run open $RUN_SLUG $RUN_RUNID)"
    fi
    if ledger_has_event "$_rc_ledger" run_end; then
        die "$E_REFUSED" "run already closed: $_rc_ledger holds a run_end line"
    fi
    utc_stamp
    _rc_ts=$REPLY
    _rc_line="{\"ts\":\"$_rc_ts\",\"level\":\"info\",\"step\":\"run\",\"event\":\"run_end\",\"message\":\"$RUN_SLUG run $RUN_RUNID closed: $_rc_status\",\"detail\":{\"status\":\"$_rc_status\",\"declared_by\":\"crewdash run close\"}}"
    ledger_append "$_rc_ledger" "$_rc_line"
    mirror_sync "runs/$RUN_SLUG/$RUN_RUNID/events.jsonl"
    _rc_claim=$DH/spool/claims/$TAG.json
    if [ -n "$TAG" ] && [ -f "$_rc_claim" ]; then
        if grep -Fq "\"workflow\":\"$RUN_SLUG\",\"run_id\":\"$RUN_RUNID\"" "$_rc_claim"; then
            _rc_opened=$(sed -n 's/.*"opened_at":"\([^"]*\)".*/\1/p' "$_rc_claim" | head -n 1)
            write_claim "$TAG" "${_rc_opened:-$_rc_ts}" "\"$_rc_ts\"" "$_rc_status"
        else
            say "note: the session's claim $_rc_claim names another run; left as it is"
        fi
    fi
    if [ "$DRY_RUN" = 1 ]; then
        plan_text "plan: end"
        return 0
    fi
    printf 'run %s/%s closed (%s)\n' "$RUN_SLUG" "$RUN_RUNID" "$_rc_status"
}

cmd_run() {
    if [ ! -f "$DH/crewdash.yaml" ]; then
        die "$E_NOT_INSTALLED" "crew-dash is not installed in $DH (no crewdash.yaml)"
    fi
    session_tag
    TAG=$REPLY
    if [ -n "$TAG" ]; then
        ph_add "$TAG" '<session-tag>'
        ph_sort
    fi
    locate_project
    case $RUN_SUB in
        open) run_open ;;
        close) run_close ;;
    esac
}

cmd_runlog() {
    abspath "$RL_RUN_DIR"
    _rl_dir=$REPLY
    if [ ! -d "$_rl_dir" ]; then
        die "$E_REFUSED" "run folder $RL_RUN_DIR does not exist (open the run first:" \
            "crewdash run open <slug> [<id>])"
    fi
    ph_add "$_rl_dir" '<RUN_DIR>'
    ph_sort
    utc_stamp
    _rl_ts=$REPLY
    json_escape "$RL_MESSAGE"
    _rl_line="{\"ts\":\"$_rl_ts\",\"level\":\"$RL_LEVEL\",\"step\":\"$RL_STEP\",\"event\":\"$RL_EVENT\",\"message\":\"$REPLY\"${RL_DETAIL:+,\"detail\":$RL_DETAIL}}"
    ledger_append "$_rl_dir/events.jsonl" "$_rl_line"
    # A run folder runs/<slug>/<id> of an installed data home: mirror its
    # ledger when the project is outside every workspace root.
    _rl_runs=$(dirname -- "$(dirname -- "$_rl_dir")")
    if [ "$(basename -- "$_rl_runs")" = runs ] && [ -f "$DH/crewdash.yaml" ]; then
        locate_project "$(dirname -- "$_rl_runs")"
        mirror_sync "${_rl_dir#"$PROJECT_DIR"/}/events.jsonl"
    fi
    if [ "$DRY_RUN" = 1 ]; then
        plan_text "plan: end"
        return 0
    fi
    printf '%s %s appended to %s/events.jsonl\n' "$RL_STEP" "$RL_EVENT" "$RL_RUN_DIR"
}

notify_raise() {
    _title=$(printf '%s' "$1" | tr -cd 'A-Za-z0-9 ._:/()#-')
    case $PLATFORM in
        macos)
            if command -v osascript >/dev/null 2>&1; then
                osascript -e "display notification \"$_title\" with title \"crew-dash\"" \
                    >/dev/null 2>&1 && return 0
            fi
            ;;
        linux)
            if command -v notify-send >/dev/null 2>&1; then
                notify-send crew-dash "$_title" >/dev/null 2>&1 && return 0
            fi
            ;;
    esac
    printf 'crew-dash alert: %s\n' "$_title"
}

cmd_notify() {
    _host_header=''
    if client_mode; then
        # The API allows only its own Host names; send one of them.
        _url="http://$CLIENT_SERVER:$PORT_API/v1/stream?types=detection"
        _host_header="Host: 127.0.0.1:$PORT_API"
    else
        require_installed
        _url="http://127.0.0.1:$PORT_API/v1/stream?types=detection"
    fi
    if ! command -v curl >/dev/null 2>&1; then
        die "$E_FAIL" "notify needs curl on the host"
    fi
    _state=$DH/logs/notify.last
    if [ "$DRY_RUN" = 1 ]; then
        plan_text "exec: curl --silent --no-buffer --header 'Accept: text/event-stream'${_host_header:+ --header '$_host_header'} $_url"
        return 0
    fi
    say "crewdash notify: following $_url (Ctrl-C to stop)"
    while :; do
        set -- curl --silent --show-error --no-buffer --header 'Accept: text/event-stream'
        if [ -n "$_host_header" ]; then
            set -- "$@" --header "$_host_header"
        fi
        if [ -s "$_state" ]; then
            set -- "$@" --header "Last-Event-ID: $(head -n 1 "$_state")"
        fi
        "$@" "$_url" | while IFS= read -r _line; do
            case $_line in
                id:*)
                    _id=$(printf '%s' "${_line#id:}" | tr -cd '0-9-')
                    printf '%s\n' "$_id" >"$_state"
                    ;;
                data:*)
                    case $_line in
                        *'"push_decision":"push"'* | *'"push_decision": "push"'*)
                            _t=$(printf '%s' "$_line" \
                                | sed -n 's/.*"finding_title"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
                            notify_raise "${_t:-new detection}"
                            ;;
                    esac
                    ;;
            esac
        done || true
        sleep 5
    done
}

# ---------------------------------------------------------------- client
#
# A client install (install --client <host>) prepares this machine to send a
# Claude Code session's data to a crew-dash stack that runs elsewhere: on the
# Docker host when Claude Code runs in a container (or on another machine,
# through a tunnel to the stack's 127.0.0.1 ports).
# It needs no Docker and builds, pulls, and starts nothing. It writes a data
# home holding:
#   crewdash.yaml    mode: client, the stack's host and ports, workspace roots
#   claude.env       the variables crewdash claude exports, with the OTLP
#                    endpoint at the stack's host
#   plugin/          the hook plugin, its intake URL pointed at the stack's host
#   spool/           claims and ledger mirrors: a link to the stack's own
#                    spool folder when --spool names it (shared into this
#                    machine by a bind mount), else a local folder
#   bin/crewdash     this script
# Telemetry and hooks travel over the network. Runs (claims and ledgers)
# reach the dashboard only through a shared folder: --spool, or a project
# folder under a workspace root of the stack that is mounted here at the
# same relative path and named with --workspace. Commands that manage the
# stack (upgrade, up, down, logs, backfill, backup, restore, audit) are
# refused in a client data home; run them on the stack's host.

# client_mode: whether the data home holds a client install.
client_mode() {
    [ -f "$DH/crewdash.yaml" ] && grep -q '^mode: client$' "$DH/crewdash.yaml"
}

# client_value <key> <default>: a top-level scalar of a client crewdash.yaml;
# result in REPLY.
client_value() {
    REPLY=''
    if [ -f "$DH/crewdash.yaml" ]; then
        REPLY=$(sed -n "s/^$1: *//p" "$DH/crewdash.yaml" | tail -n 1)
        REPLY=${REPLY%\"}
        REPLY=${REPLY#\"}
    fi
    if [ -z "$REPLY" ]; then
        REPLY=$2
    fi
}

# client_load: the stack's host and ports from a client crewdash.yaml.
client_load() {
    client_value server ''
    CLIENT_SERVER=$REPLY
    client_value port_ui 8501
    PORT_UI=$REPLY
    client_value port_api 8502
    PORT_API=$REPLY
    client_value port_otlp_grpc 4317
    PORT_OTLP_GRPC=$REPLY
    client_value port_otlp_http 4318
    PORT_OTLP_HTTP=$REPLY
    client_value port_intake "$INTAKE_PORT"
    PORT_INTAKE=$REPLY
}

# check_client_host <value>: a host name or IPv4 address, without a scheme,
# port, or path.
check_client_host() {
    case $1 in
        '' | *[!A-Za-z0-9.-]* | [.-]* | *[.-])
            usage_error "--client: give a host name or IPv4 address (for example host.docker.internal)"
            ;;
    esac
    if [ "${#1}" -gt 253 ]; then
        usage_error "--client: at most 253 characters"
    fi
}

# client_refuse: stop a stack command in a client data home.
client_refuse() {
    die "$E_USAGE" "$DH is a client install (stack at ${CLIENT_SERVER:-unknown});" \
        "run '$COMMAND' on the stack's host"
}

# client_env_render <mapping> <out>: claude.env from launcher_env in
# contracts/otel_mapping.yaml plus the exporter settings, as
# crewdash.admin.render.render_claude_env writes it, with the OTLP endpoint at
# the stack's host. Keep CLAUDE_EXPORTER_ENV in render.py and the list below
# in step.
client_env_render() {
    awk -v endpoint="http://$CLIENT_SERVER:$PORT_OTLP_GRPC" '
        function strip(s) {
            sub(/[ \t]+#.*$/, "", s)
            sub(/^[ \t]+/, "", s)
            sub(/[ \t]+$/, "", s)
            if (s ~ /^".*"$/ || s ~ /^\047.*\047$/) s = substr(s, 2, length(s) - 2)
            return s
        }
        function check(name) {
            if (name !~ /^[A-Z][A-Z0-9_]*$/) { bad = name; exit 3 }
        }
        BEGIN {
            print "# Written by crewdash install --client: the variables crewdash claude"
            print "# exports before it starts claude. Content logging stays off."
        }
        /^launcher_env:/ { inside = 1; next }
        inside && /^[^ \t#]/ { inside = 0 }
        !inside { next }
        /^[ \t]+set:[ \t]*$/ { part = "set"; next }
        /^[ \t]+unset:[ \t]*$/ { part = "unset"; next }
        part == "set" && /^[ \t]+[A-Za-z0-9_]+:/ {
            line = $0
            sub(/^[ \t]+/, "", line)
            name = line
            sub(/:.*$/, "", name)
            value = line
            sub(/^[^:]*:/, "", value)
            check(name)
            sets[++n_set] = name "=" strip(value)
            next
        }
        part == "unset" && /^[ \t]+-[ \t]/ {
            name = $0
            sub(/^[ \t]+-[ \t]+/, "", name)
            name = strip(name)
            check(name)
            unsets[++n_unset] = name
            next
        }
        END {
            if (bad != "") exit 3
            if (n_set == 0) exit 4
            for (i = 1; i <= n_set; i++) print sets[i]
            print "OTEL_METRICS_EXPORTER=otlp"
            print "OTEL_LOGS_EXPORTER=otlp"
            print "OTEL_TRACES_EXPORTER=otlp"
            print "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1"
            print "OTEL_EXPORTER_OTLP_PROTOCOL=grpc"
            print "OTEL_METRIC_EXPORT_INTERVAL=10000"
            print "OTEL_LOGS_EXPORT_INTERVAL=5000"
            print "OTEL_EXPORTER_OTLP_ENDPOINT=" endpoint
            for (i = 1; i <= n_unset; i++) print "unset " unsets[i]
        }
    ' "$1" >"$2"
}

# client_yaml_write <out>: the client crewdash.yaml.
client_yaml_write() {
    {
        printf '%s\n' "# Written by crewdash install --client. A client data home: the stack runs"
        printf '%s\n' "# at the server below; this machine runs no crew-dash services."
        printf 'created: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
        printf '%s\n' "mode: client"
        printf 'server: %s\n' "$CLIENT_SERVER"
        printf 'port_ui: %s\n' "$PORT_UI"
        printf 'port_api: %s\n' "$PORT_API"
        printf 'port_otlp_grpc: %s\n' "$PORT_OTLP_GRPC"
        printf 'port_otlp_http: %s\n' "$PORT_OTLP_HTTP"
        printf 'port_intake: %s\n' "$PORT_INTAKE"
        printf 'spool: "%s"\n' "${CLIENT_SPOOL:-local}"
        printf 'checkout: "%s"\n' "$REPO"
        if [ -n "$WORKSPACES" ]; then
            printf '%s\n' "workspace_roots:"
            while IFS= read -r _cy_ws; do
                if [ -n "$_cy_ws" ]; then
                    printf '  - "%s"\n' "$_cy_ws"
                fi
            done <<EOF
$WORKSPACES
EOF
        else
            printf '%s\n' "workspace_roots: []"
        fi
    } >"$1"
}

# client_plugin_copy: the hook plugin from the checkout, its intake URL at
# the stack's host.
client_plugin_copy() {
    _cp_src=$REPO/plugins/crewdash-hooks
    _cp_dst=$DH/plugin/crewdash-hooks
    _cp_url="http://$CLIENT_SERVER:$PORT_INTAKE/v1/hooks"
    plan_text "file: copy $_cp_src to $_cp_dst (intake URL $_cp_url)"
    if [ "$DRY_RUN" = 1 ]; then
        return 0
    fi
    if [ ! -f "$_cp_src/.claude-plugin/plugin.json" ]; then
        die "$E_FAIL" "the hook plugin is missing from the checkout ($_cp_src)"
    fi
    rm -rf "$_cp_dst.tmp"
    mkdir -p "$DH/plugin"
    cp -R "$_cp_src" "$_cp_dst.tmp"
    for _cp_file in "$_cp_dst.tmp/hooks/hooks.json" "$_cp_dst.tmp/.claude-plugin/plugin.json"; do
        sed "s#http://127\.0\.0\.1:$INTAKE_PORT/v1/hooks#$_cp_url#g; s#127\.0\.0\.1:$INTAKE_PORT#$CLIENT_SERVER:$PORT_INTAKE#g" \
            "$_cp_file" >"$_cp_file.new"
        mv -f "$_cp_file.new" "$_cp_file"
    done
    # Claude Code blocks HTTP hooks whose host resolves to a private or
    # link-local address (host.docker.internal does) and allows only loopback,
    # so each HTTP hook becomes an exec-form curl command hook, the form the
    # plugin's SessionStart hook already uses. They run in the background
    # (async), except SessionEnd, which runs in the foreground so it is sent
    # before the session exits.
    if ! client_hooks_to_curl "$_cp_dst.tmp/hooks/hooks.json" "$_cp_url" \
        >"$_cp_dst.tmp/hooks/hooks.json.new"; then
        rm -rf "$_cp_dst.tmp"
        die "$E_FAIL" "could not convert the hook plugin's HTTP hooks"
    fi
    mv -f "$_cp_dst.tmp/hooks/hooks.json.new" "$_cp_dst.tmp/hooks/hooks.json"
    if grep -q "127\.0\.0\.1:$INTAKE_PORT" "$_cp_dst.tmp/hooks/hooks.json" \
        || grep -q '"type": *"http"' "$_cp_dst.tmp/hooks/hooks.json"; then
        rm -rf "$_cp_dst.tmp"
        die "$E_FAIL" "could not point the hook plugin at $_cp_url"
    fi
    rm -rf "$_cp_dst"
    mv "$_cp_dst.tmp" "$_cp_dst"
}

# client_hooks_to_curl <hooks.json> <url>: the file on stdout with every HTTP
# hook ("type": "http", then its "url" and "timeout" lines, as the plugin
# writes them) replaced by a curl command hook posting stdin to <url>.
client_hooks_to_curl() {
    awk -v url="$2" '
        /^    "[A-Za-z]+": \[/ {
            event = $0
            sub(/^    "/, "", event)
            sub(/".*$/, "", event)
        }
        /"type": *"http",[ \t]*$/ {
            indent = $0
            sub(/".*$/, "", indent)
            if ((getline url_line) <= 0 || url_line !~ /"url":/) exit 3
            if ((getline timeout_line) <= 0 || timeout_line !~ /"timeout":/) exit 3
            timeout = timeout_line
            sub(/^.*"timeout": */, "", timeout)
            sub(/[^0-9].*$/, "", timeout)
            print indent "\"type\": \"command\","
            print indent "\"command\": \"curl\","
            print indent "\"args\": ["
            print indent "  \"--silent\","
            print indent "  \"--max-time\","
            print indent "  \"1\","
            print indent "  \"--output\","
            print indent "  \"/dev/null\","
            print indent "  \"--header\","
            print indent "  \"Content-Type: application/json\","
            print indent "  \"--data-binary\","
            print indent "  \"@-\","
            print indent "  \"" url "\""
            print indent "],"
            if (event != "SessionEnd") print indent "\"async\": true,"
            print indent "\"timeout\": " timeout
            converted++
            next
        }
        { print }
        END { if (converted == 0) exit 4 }
    ' "$1"
}

# client_spool_setup: link spool to the stack's shared spool (--spool), or
# keep a local one. Never deletes a folder that holds files.
client_spool_setup() {
    _cs_link=$DH/spool
    if [ -n "$CLIENT_SPOOL" ]; then
        plan_text "file: link $_cs_link to $CLIENT_SPOOL"
        if [ "$DRY_RUN" = 1 ]; then
            return 0
        fi
        if [ ! -d "$CLIENT_SPOOL" ]; then
            die "$E_PREFLIGHT" "--spool: $CLIENT_SPOOL is not a folder (mount the stack's" \
                "<data home>/spool here first)"
        fi
        _cs_probe=$CLIENT_SPOOL/.crewdash-client-probe.$$
        if ! : >"$_cs_probe" 2>/dev/null; then
            die "$E_PREFLIGHT" "--spool: $CLIENT_SPOOL is not writable"
        fi
        rm -f "$_cs_probe"
        if [ -L "$_cs_link" ]; then
            rm -f "$_cs_link"
        elif [ -d "$_cs_link" ]; then
            if [ -n "$(ls -A "$_cs_link" 2>/dev/null | grep -v '^claims$\|^runs$')" ] \
                || [ -n "$(ls -A "$_cs_link/claims" 2>/dev/null)" ] \
                || [ -n "$(ls -A "$_cs_link/runs" 2>/dev/null)" ]; then
                die "$E_REFUSED" "$_cs_link holds files; move them into $CLIENT_SPOOL first"
            fi
            rm -rf "$_cs_link"
        fi
        mkdir -p "$CLIENT_SPOOL/claims" "$CLIENT_SPOOL/runs"
        ln -s "$CLIENT_SPOOL" "$_cs_link"
    else
        plan_text "file: mkdir $_cs_link/claims (mode 0700) and $_cs_link/runs"
        if [ "$DRY_RUN" = 1 ]; then
            return 0
        fi
        if [ -L "$_cs_link" ]; then
            rm -f "$_cs_link"
        fi
        mkdir -p "$_cs_link/claims" "$_cs_link/runs"
        chmod 700 "$_cs_link/claims"
    fi
}

# client_probe <url> [<host header>]: the HTTP status curl reads, or 000 when
# the connection failed; result in REPLY.
client_probe() {
    set -- "$1" "${2:-}"
    if [ -n "$2" ]; then
        REPLY=$(curl --silent --output /dev/null --max-time 5 --write-out '%{http_code}' \
            --header "Host: $2" "$1" 2>/dev/null) || true
    else
        REPLY=$(curl --silent --output /dev/null --max-time 5 --write-out '%{http_code}' \
            "$1" 2>/dev/null) || true
    fi
    REPLY=${REPLY:-000}
}

# client_tcp <port>: whether a TCP connection to the stack's host opens;
# result in REPLY: ok, fail, or unknown (curl lacks telnet support).
client_tcp() {
    _ct_rc=0
    curl --silent --output /dev/null --max-time 3 "telnet://$CLIENT_SERVER:$1" \
        </dev/null >/dev/null 2>&1 || _ct_rc=$?
    # Connected: 0, or 28 when the server stays quiet until the timeout.
    # 1 or 4: curl has no telnet support. Anything else: no connection.
    case $_ct_rc in
        0 | 28) REPLY=ok ;;
        1 | 4) REPLY=unknown ;;
        *) REPLY=fail ;;
    esac
}

# client_check <status> <name> <detail>: record one check line.
CLIENT_PROBLEMS=0
CLIENT_WARNINGS=0
CLIENT_JSON=''
client_check() {
    case $1 in
        fail) CLIENT_PROBLEMS=$((CLIENT_PROBLEMS + 1)) ;;
        warn) CLIENT_WARNINGS=$((CLIENT_WARNINGS + 1)) ;;
    esac
    if [ "$JSON" = 1 ]; then
        _cc_detail=$(printf '%s' "$3" | sed 's/\\/\\\\/g; s/"/\\"/g')
        CLIENT_JSON="${CLIENT_JSON:+$CLIENT_JSON,}{\"check\":\"$2\",\"status\":\"$1\",\"detail\":\"$_cc_detail\"}"
    else
        printf '%-5s %-14s %s\n' "$1" "$2" "$3"
    fi
}

# client_checks: files, tools, the stack's endpoints, and the spool.
client_checks() {
    for _ck_file in crewdash.yaml claude.env plugin/crewdash-hooks/hooks/hooks.json bin/crewdash; do
        if [ -f "$DH/$_ck_file" ]; then
            client_check ok files "$DH/$_ck_file"
        else
            client_check fail files "missing $DH/$_ck_file (re-run install --client)"
        fi
    done
    if [ -f "$DH/plugin/crewdash-hooks/hooks/hooks.json" ]; then
        if grep -q '"type": *"http"' "$DH/plugin/crewdash-hooks/hooks/hooks.json"; then
            client_check fail plugin "HTTP hooks to a private address are blocked by Claude Code; re-run install to convert them"
        elif grep -q "http://$CLIENT_SERVER:$PORT_INTAKE/v1/hooks" "$DH/plugin/crewdash-hooks/hooks/hooks.json" \
            && ! grep -q "127\.0\.0\.1:$INTAKE_PORT" "$DH/plugin/crewdash-hooks/hooks/hooks.json"; then
            client_check ok plugin "hooks post to http://$CLIENT_SERVER:$PORT_INTAKE/v1/hooks through curl"
        else
            client_check fail plugin "hooks do not post to $CLIENT_SERVER:$PORT_INTAKE (re-run install --client)"
        fi
    fi
    if command -v curl >/dev/null 2>&1; then
        client_check ok curl "$(command -v curl)"
    else
        client_check fail curl "curl is not on PATH (the SessionStart hook and these checks need it)"
        return 0
    fi
    if command -v claude >/dev/null 2>&1; then
        client_check ok claude "$(command -v claude)"
    else
        client_check warn claude "claude is not on PATH (install Claude Code before crewdash claude)"
    fi
    client_probe "http://$CLIENT_SERVER:$PORT_API/v1/health" "127.0.0.1:$PORT_API"
    case $REPLY in
        200) client_check ok api "http://$CLIENT_SERVER:$PORT_API/v1/health answered 200" ;;
        000) client_check fail api "no answer from $CLIENT_SERVER:$PORT_API (is the stack running? is the host name right?)" ;;
        *) client_check fail api "http://$CLIENT_SERVER:$PORT_API/v1/health answered $REPLY" ;;
    esac
    client_probe "http://$CLIENT_SERVER:$PORT_INTAKE/v1/hooks"
    case $REPLY in
        405) client_check ok intake "http://$CLIENT_SERVER:$PORT_INTAKE/v1/hooks is listening" ;;
        000) client_check fail intake "no answer from $CLIENT_SERVER:$PORT_INTAKE (hook events will be lost)" ;;
        *) client_check warn intake "GET http://$CLIENT_SERVER:$PORT_INTAKE/v1/hooks answered $REPLY (expected 405)" ;;
    esac
    client_probe "http://$CLIENT_SERVER:$PORT_OTLP_HTTP/v1/traces"
    case $REPLY in
        405) client_check ok otlp_http "http://$CLIENT_SERVER:$PORT_OTLP_HTTP/v1/traces is listening" ;;
        000) client_check warn otlp_http "no answer from $CLIENT_SERVER:$PORT_OTLP_HTTP" ;;
        *) client_check warn otlp_http "GET /v1/traces answered $REPLY (expected 405)" ;;
    esac
    client_tcp "$PORT_OTLP_GRPC"
    case $REPLY in
        ok) client_check ok otlp_grpc "$CLIENT_SERVER:$PORT_OTLP_GRPC accepts connections (claude.env exports to it)" ;;
        unknown) client_check warn otlp_grpc "not tested: this curl cannot open a raw TCP connection" ;;
        *) client_check fail otlp_grpc "no connection to $CLIENT_SERVER:$PORT_OTLP_GRPC (telemetry will be lost)" ;;
    esac
    if [ -f "$DH/client-token.header" ]; then
        _cc_code=$(curl --silent --max-time 5 --output "$DH/.token-check.$$" --write-out '%{http_code}' \
            --header @"$DH/client-token.header" \
            "http://$CLIENT_SERVER:$PORT_INTAKE/v1/runs/token" 2>/dev/null) || true
        _cc_body=$(cat "$DH/.token-check.$$" 2>/dev/null || true)
        rm -f "$DH/.token-check.$$"
        _cc_scope=$(printf '%s' "$_cc_body" | sed -n 's/.*"scope":"\([^"]*\)".*/\1/p')
        case ${_cc_code:-000} in
            200) client_check ok uploads "the stack accepts this client's token (runs appear under project $_cc_scope)" ;;
            401) client_check fail uploads "the stack refuses this client's token (revoked? make a new one)" ;;
            404) client_check fail uploads "the stack has no client tokens, or predates run uploads" ;;
            *) client_check fail uploads "no answer from http://$CLIENT_SERVER:$PORT_INTAKE/v1/runs/token (HTTP ${_cc_code:-000})" ;;
        esac
    fi
    client_value spool local
    if [ -f "$DH/client-token.header" ]; then
        :
    elif [ -L "$DH/spool" ]; then
        if [ -d "$DH/spool/claims" ] && : >"$DH/spool/.crewdash-client-probe.$$" 2>/dev/null; then
            rm -f "$DH/spool/.crewdash-client-probe.$$"
            client_check ok spool "shared: $DH/spool -> $REPLY (runs and claims reach the stack)"
        else
            client_check fail spool "$DH/spool -> $REPLY is missing or not writable (is the mount there?)"
        fi
    elif [ -n "$(sed -n '/^workspace_roots:/,/^[^ ]/p' "$DH/crewdash.yaml" 2>/dev/null | grep '^  - ')" ]; then
        client_check warn spool "local; runs reach the stack only from projects under a mounted workspace root"
    else
        client_check warn spool "local; sessions reach the stack, runs and claims stay here (see install --spool)"
    fi
}

# ---- client run uploads
#
# With a client token (install --client <host> --token-file <file>), a client
# sends its run ledgers and claims to the stack's intake (POST
# /v1/runs/ledger and /v1/runs/claim) instead of keeping them in a local
# spool the stack cannot read. The token sits in $DH/client-token.header
# (0600) as the Authorization header curl reads with -H @file, so it never
# appears on a command line. Upload state (the ledger length the stack holds)
# is kept in $DH/uploads/<workflow>/<run id>.offset; the stack is the
# authority: a 409 reply carries its length and the client resends from there.
# A failed upload only warns: crewdash sync sends what is missing later.

UPLOAD_CHUNK=1048576

uploads_on() {
    client_mode && [ -f "$DH/client-token.header" ]
}

# upload_post <path?query> <content type> <file>: POST the file to the
# intake; REPLY is the HTTP status (000 when unreachable), UPLOAD_BODY the
# reply body.
upload_post() {
    _up_resp=$DH/uploads/.reply.$$
    REPLY=$(curl --silent --max-time 15 --output "$_up_resp" --write-out '%{http_code}' \
        --header @"$DH/client-token.header" --header "Content-Type: $2" --header 'Expect:' \
        --data-binary @"$3" "http://$CLIENT_SERVER:$PORT_INTAKE$1" 2>/dev/null) || true
    REPLY=${REPLY:-000}
    UPLOAD_BODY=''
    if [ -f "$_up_resp" ]; then
        UPLOAD_BODY=$(cat "$_up_resp")
        rm -f "$_up_resp"
    fi
}

# upload_size: the "size" number in UPLOAD_BODY, or empty.
upload_size() {
    REPLY=$(printf '%s' "$UPLOAD_BODY" | sed -n 's/.*"size":\([0-9][0-9]*\).*/\1/p')
}

# upload_ledger <rel>: send the complete lines of $PROJECT_DIR/<rel>
# (runs/<workflow>/<run id>/events.jsonl) the stack does not hold yet, in
# parts of at most UPLOAD_CHUNK bytes.
upload_ledger() {
    _ul_src=$PROJECT_DIR/$1
    _ul_rest=${1#runs/}
    _ul_wf=${_ul_rest%%/*}
    _ul_rest=${_ul_rest#*/}
    _ul_id=${_ul_rest%%/*}
    plan_text "upload: $_ul_src to http://$CLIENT_SERVER:$PORT_INTAKE/v1/runs/ledger"
    if [ "$DRY_RUN" = 1 ] || [ ! -f "$_ul_src" ]; then
        return 0
    fi
    mkdir -p "$DH/uploads/$_ul_wf"
    chmod 700 "$DH/uploads"
    _ul_state=$DH/uploads/$_ul_wf/$_ul_id.offset
    _ul_part=$DH/uploads/.part.$$
    _ul_off=0
    if [ -f "$_ul_state" ]; then
        _ul_off=$(cat "$_ul_state")
        case $_ul_off in
            '' | *[!0-9]*) _ul_off=0 ;;
        esac
    fi
    _ul_conflicts=0
    while :; do
        _ul_size=$(wc -c <"$_ul_src" | tr -d ' ')
        if [ "$_ul_off" -ge "$_ul_size" ]; then
            if [ "$_ul_off" -gt "$_ul_size" ]; then
                say "warning: $_ul_src is shorter than the stack's copy (was the ledger edited?);" \
                    "it is not uploaded"
            fi
            break
        fi
        tail -c +"$((_ul_off + 1))" "$_ul_src" | head -c "$UPLOAD_CHUNK" >"$_ul_part.raw"
        _ul_lines=$(LC_ALL=C tr -cd '\n' <"$_ul_part.raw" | wc -c | tr -d ' ')
        if [ "$_ul_lines" = 0 ]; then
            # Only a line still being written, or one longer than a part.
            break
        fi
        head -n "$_ul_lines" "$_ul_part.raw" >"$_ul_part"
        upload_post "/v1/runs/ledger?workflow=$_ul_wf&run_id=$_ul_id&offset=$_ul_off" \
            application/x-ndjson "$_ul_part"
        case $REPLY in
            200)
                upload_size
                if [ -z "$REPLY" ]; then
                    say "warning: unexpected reply from the intake; run crewdash sync later"
                    break
                fi
                _ul_off=$REPLY
                printf '%s\n' "$_ul_off" >"$_ul_state"
                ;;
            409)
                upload_size
                case $UPLOAD_BODY in
                    *upload_closed*)
                        say "warning: the stack holds $_ul_wf/$_ul_id as closed; later lines are not uploaded"
                        break
                        ;;
                esac
                _ul_conflicts=$((_ul_conflicts + 1))
                if [ -z "$REPLY" ] || [ "$_ul_conflicts" -gt 3 ]; then
                    say "warning: upload of $_ul_wf/$_ul_id conflicts with the stack's copy"
                    break
                fi
                _ul_off=$REPLY
                printf '%s\n' "$_ul_off" >"$_ul_state"
                ;;
            *)
                say "warning: upload of $_ul_wf/$_ul_id failed (HTTP $REPLY${UPLOAD_BODY:+: $UPLOAD_BODY});" \
                    "run crewdash sync later"
                break
                ;;
        esac
    done
    rm -f "$_ul_part" "$_ul_part.raw"
}

# upload_claim <tag> <file>: send a claim; the stack files it under the
# token's scope.
upload_claim() {
    plan_text "upload: $2 to http://$CLIENT_SERVER:$PORT_INTAKE/v1/runs/claim"
    if [ "$DRY_RUN" = 1 ]; then
        return 0
    fi
    mkdir -p "$DH/uploads"
    chmod 700 "$DH/uploads"
    upload_post "/v1/runs/claim?tag=$1" application/json "$2"
    if [ "$REPLY" != 200 ]; then
        say "warning: claim upload failed (HTTP $REPLY${UPLOAD_BODY:+: $UPLOAD_BODY});" \
            "run crewdash sync later"
    fi
}

# client_token_store: copy --token-file into $DH/client-token.header (0600).
client_token_store() {
    if [ -z "$CLIENT_TOKEN_FILE" ]; then
        return 0
    fi
    if [ ! -f "$CLIENT_TOKEN_FILE" ] || [ ! -r "$CLIENT_TOKEN_FILE" ]; then
        die "$E_PREFLIGHT" "--token-file: $CLIENT_TOKEN_FILE is not a readable file"
    fi
    _ct_token=$(sed -n '1{s/[[:space:]]*$//;p;}' "$CLIENT_TOKEN_FILE")
    if ! printf '%s\n' "$_ct_token" | grep -Eq '^cdt_[A-Za-z0-9_-]{32,128}$'; then
        die "$E_PREFLIGHT" "--token-file: $CLIENT_TOKEN_FILE does not hold a client token" \
            "(make one on the stack's host: crewdash client-token new --name <name>)"
    fi
    plan_text "file: write $DH/client-token.header (mode 0600; runs upload to the stack)"
    if [ "$DRY_RUN" = 1 ]; then
        return 0
    fi
    (
        umask 077
        printf 'Authorization: Bearer %s\n' "$_ct_token" >"$DH/client-token.header.tmp"
    )
    mv -f "$DH/client-token.header.tmp" "$DH/client-token.header"
    _ct_token=''
}

# cmd_client_sync: upload every ledger of the project in the current folder
# and its claims that the stack does not hold yet.
cmd_client_sync() {
    if ! uploads_on; then
        die "$E_USAGE" "no client token in $DH; re-run" \
            "install --client $CLIENT_SERVER --token-file <file> (from: crewdash client-token new on the stack's host)"
    fi
    locate_project
    if [ -z "$MIRROR_DIR" ]; then
        say "$PROJECT_DIR is under a workspace root the stack reads itself; nothing to upload"
        return 0
    fi
    _cs_count=0
    for _cs_ledger in "$PROJECT_DIR"/runs/*/*/events.jsonl; do
        if [ ! -f "$_cs_ledger" ]; then
            continue
        fi
        upload_ledger "${_cs_ledger#"$PROJECT_DIR"/}"
        _cs_count=$((_cs_count + 1))
    done
    json_escape "$PROJECT_DIR"
    _cs_dir="\"project_dir\":\"$REPLY\""
    _cs_claims=0
    for _cs_claim in "$DH"/spool/claims/*.json; do
        if [ -f "$_cs_claim" ] && grep -qF "$_cs_dir" "$_cs_claim"; then
            _cs_tag=$(basename -- "$_cs_claim" .json)
            upload_claim "$_cs_tag" "$_cs_claim"
            _cs_claims=$((_cs_claims + 1))
        fi
    done
    if [ "$DRY_RUN" = 1 ]; then
        printf '%s\n' "plan: end"
        return 0
    fi
    say "crewdash: synced $_cs_count run ledger(s) and $_cs_claims claim(s) of $PROJECT_DIR" \
        "to $CLIENT_SERVER"
}

cmd_client_install() {
    if [ -z "$REPO" ] && client_mode; then
        # An installed copy re-running install: the checkout it came from.
        client_value checkout ''
        if [ -n "$REPLY" ] && [ -f "$REPLY/plugins/crewdash-hooks/.claude-plugin/plugin.json" ] \
            && [ -f "$REPLY/contracts/otel_mapping.yaml" ]; then
            REPO=$REPLY
            ph_add "$REPO" '<REPO>'
            ph_sort
        fi
    fi
    if [ -z "$REPO" ]; then
        die "$E_USAGE" "install --client runs from a crew-dash checkout:" \
            "sh scripts/setup.sh install --client <host>"
    fi
    if [ -f "$DH/compose/compose.yaml" ]; then
        die "$E_REFUSED" "$DH holds a full crew-dash install; pass another --data-home for the client"
    fi
    if [ -n "$CLIENT_SPOOL" ] && { [ -n "$CLIENT_TOKEN_FILE" ] || [ -f "$DH/client-token.header" ]; }; then
        die "$E_USAGE" "--spool and a client token are two ways to share runs; use one"             "(uninstall the client to drop the token)"
    fi
    if [ -n "$CLIENT_TOKEN_FILE" ]; then
        check_path_text --token-file "$CLIENT_TOKEN_FILE"
    fi
    if [ -n "$CLIENT_SPOOL" ]; then
        check_path_text --spool "$CLIENT_SPOOL"
        abspath "$CLIENT_SPOOL"
        CLIENT_SPOOL=$REPLY
        ph_add "$CLIENT_SPOOL" '<SPOOL>'
        ph_sort
    fi
    step "client data home (stack at $CLIENT_SERVER)"
    plan_text "file: mkdir $DH (mode 0700)"
    plan_text "file: write $DH/crewdash.yaml (mode client, server $CLIENT_SERVER)"
    plan_text "file: write $DH/claude.env (OTLP endpoint http://$CLIENT_SERVER:$PORT_OTLP_GRPC)"
    if [ "$DRY_RUN" = 0 ]; then
        mkdir -p "$DH"
        chmod 700 "$DH"
        if ! client_env_render "$REPO/contracts/otel_mapping.yaml" "$DH/claude.env.tmp"; then
            rm -f "$DH/claude.env.tmp"
            die "$E_FAIL" "cannot read launcher_env from $REPO/contracts/otel_mapping.yaml"
        fi
        chmod 644 "$DH/claude.env.tmp"
        mv -f "$DH/claude.env.tmp" "$DH/claude.env"
    fi
    client_plugin_copy
    client_spool_setup
    client_token_store
    if [ "$DRY_RUN" = 0 ]; then
        client_yaml_write "$DH/crewdash.yaml.tmp"
        mv -f "$DH/crewdash.yaml.tmp" "$DH/crewdash.yaml"
    fi
    self_install
    if [ "$DRY_RUN" = 1 ]; then
        printf '%s\n' "plan: end"
        return 0
    fi
    step "check the stack at $CLIENT_SERVER"
    client_checks
    cat <<EOF

crew-dash client installed in $DH (stack at $CLIENT_SERVER).
  Dashboard (from the stack's host): http://127.0.0.1:$PORT_UI/
  Dashboard (from here):             http://$CLIENT_SERVER:$PORT_UI/

Put the crewdash command on PATH (this script never edits shell profiles):
  export PATH="$DH/bin:\$PATH"

Start sessions from the project folder:
  crewdash claude --workflow <slug> -- <claude arguments>
Check the client any time:
  crewdash doctor
EOF
    if [ "$CLIENT_PROBLEMS" -gt 0 ]; then
        say "crewdash: $CLIENT_PROBLEMS check(s) failed above; sessions may not reach the stack"
    fi
}

cmd_client_status() {
    client_checks
    if [ "$JSON" = 1 ]; then
        printf '{"mode":"client","server":"%s","problems":%s,"warnings":%s,"checks":[%s]}\n' \
            "$CLIENT_SERVER" "$CLIENT_PROBLEMS" "$CLIENT_WARNINGS" "$CLIENT_JSON"
    fi
    if [ "$CLIENT_PROBLEMS" -gt 0 ]; then
        if [ "$COMMAND" = status ]; then
            exit "$E_HEALTH"
        fi
        exit "$E_DOCTOR"
    fi
}

cmd_client_uninstall() {
    step "remove the client install from $DH"
    for _cu_path in "$DH/bin/crewdash" "$DH/claude.env" "$DH/crewdash.yaml" \
        "$DH/client-token.header" "$DH/uploads"; do
        plan_text "file: remove $_cu_path"
    done
    plan_text "file: remove $DH/plugin"
    if [ -L "$DH/spool" ]; then
        plan_text "file: remove the link $DH/spool (the shared spool stays)"
    elif [ "$PURGE" = 1 ]; then
        plan_text "file: remove $DH/spool"
    fi
    if [ "$DRY_RUN" = 1 ]; then
        printf '%s\n' "plan: end"
        return 0
    fi
    if [ "$PURGE" = 1 ] && [ "$YES" = 0 ] && [ ! -L "$DH/spool" ]; then
        printf 'Type yes to delete the local spool %s: ' "$DH/spool" >&2
        _cu_answer=''
        read -r _cu_answer || true
        if [ "$_cu_answer" != yes ]; then
            die "$E_ABORTED" "aborted; nothing was removed"
        fi
    fi
    rm -f "$DH/bin/crewdash" "$DH/claude.env" "$DH/client-token.header"
    rm -rf "$DH/plugin" "$DH/uploads"
    rmdir "$DH/bin" 2>/dev/null || true
    if [ -L "$DH/spool" ]; then
        rm -f "$DH/spool"
    elif [ "$PURGE" = 1 ]; then
        rm -rf "$DH/spool"
    fi
    if [ -d "$DH/spool" ]; then
        # crewdash.yaml stays with the spool, so uninstall --purge still finds
        # the client data home.
        say "Client removed. Kept the local spool $DH/spool and $DH/crewdash.yaml"
        say "(sh scripts/setup.sh uninstall --purge --data-home $DH deletes them)."
    else
        rm -f "$DH/crewdash.yaml"
        rmdir "$DH" 2>/dev/null || true
        say "Client removed."
    fi
}

# ------------------------------------------------------------------ main

main() {
    while [ "$#" -gt 0 ]; do
        case $1 in
            -h | --help)
                case $COMMAND in
                    run) run_usage ;;
                    runlog) runlog_usage ;;
                esac
                usage
                exit 0
                ;;
            --status)
                need_value "$@"
                STATUS_OPT=$2
                shift
                ;;
            --status=*) STATUS_OPT=${1#*=} ;;
            --run-dir)
                need_value "$@"
                RL_RUN_DIR=$2
                shift
                ;;
            --run-dir=*) RL_RUN_DIR=${1#*=} ;;
            --step)
                need_value "$@"
                RL_STEP=$2
                shift
                ;;
            --step=*) RL_STEP=${1#*=} ;;
            --event)
                need_value "$@"
                RL_EVENT=$2
                shift
                ;;
            --event=*) RL_EVENT=${1#*=} ;;
            --message)
                need_value "$@"
                RL_MESSAGE=$2
                shift
                ;;
            --message=*) RL_MESSAGE=${1#*=} ;;
            --level)
                need_value "$@"
                RL_LEVEL=$2
                shift
                ;;
            --level=*) RL_LEVEL=${1#*=} ;;
            --detail)
                need_value "$@"
                RL_DETAIL=$2
                shift
                ;;
            --detail=*) RL_DETAIL=${1#*=} ;;
            --data-home)
                need_value "$@"
                DATA_HOME_OPT=$2
                shift
                ;;
            --data-home=*) DATA_HOME_OPT=${1#*=} ;;
            --workspace)
                need_value "$@"
                add_workspace "$2"
                shift
                ;;
            --workspace=*) add_workspace "${1#*=}" ;;
            --transcripts)
                need_value "$@"
                TRANSCRIPTS_OPT=$2
                shift
                ;;
            --transcripts=*) TRANSCRIPTS_OPT=${1#*=} ;;
            --ports)
                need_value "$@"
                PORTS_OPT=$2
                shift
                ;;
            --ports=*) PORTS_OPT=${1#*=} ;;
            --image)
                need_value "$@"
                IMAGE_OPT=$2
                shift
                ;;
            --image=*) IMAGE_OPT=${1#*=} ;;
            --client)
                need_value "$@"
                CLIENT_OPT=$2
                shift
                ;;
            --client=*) CLIENT_OPT=${1#*=} ;;
            --spool)
                need_value "$@"
                CLIENT_SPOOL=$2
                shift
                ;;
            --spool=*) CLIENT_SPOOL=${1#*=} ;;
            --token-file)
                need_value "$@"
                CLIENT_TOKEN_FILE=$2
                shift
                ;;
            --token-file=*) CLIENT_TOKEN_FILE=${1#*=} ;;
            --name)
                need_value "$@"
                CT_NAME=$2
                shift
                ;;
            --name=*) CT_NAME=${1#*=} ;;
            --scope)
                need_value "$@"
                CT_SCOPE=$2
                shift
                ;;
            --scope=*) CT_SCOPE=${1#*=} ;;
            --project)
                need_value "$@"
                PROJECT_OPT=$2
                shift
                ;;
            --project=*) PROJECT_OPT=${1#*=} ;;
            --offline) OFFLINE=1 ;;
            --dry-run) DRY_RUN=1 ;;
            --purge) PURGE=1 ;;
            --yes) YES=1 ;;
            --json) JSON=1 ;;
            --run)
                need_value "$@"
                RUN_ID=$2
                shift
                ;;
            --run=*) RUN_ID=${1#*=} ;;
            --workflow)
                need_value "$@"
                WORKFLOW=$2
                shift
                ;;
            --workflow=*) WORKFLOW=${1#*=} ;;
            --)
                shift
                break
                ;;
            -*) usage_error "unknown option: $1" ;;
            *)
                if [ "$COMMAND" = audit ] && [ -z "$EXTRA" ]; then
                    if [ "$1" != verify ]; then
                        usage_error "unknown command: audit $1 (did you mean audit verify?)"
                    fi
                    EXTRA=verify
                else
                    set_command "$1"
                fi
                ;;
        esac
        shift
    done
    COMMAND=${COMMAND:-install}
    if [ "$#" -gt 0 ] && [ "$COMMAND" != claude ]; then
        usage_error "arguments after -- are only for claude"
    fi
    if [ "$COMMAND" = audit ] && [ "$EXTRA" != verify ]; then
        usage_error "use: crewdash audit verify"
    fi
    if [ "$PURGE" = 1 ] && [ "$COMMAND" != uninstall ]; then
        usage_error "--purge is an uninstall option"
    fi
    if [ "$YES" = 1 ] && [ "$PURGE" = 0 ]; then
        usage_error "--yes confirms uninstall --purge and goes with it"
    fi
    if [ "$JSON" = 1 ] && [ "$COMMAND" != status ] && [ "$COMMAND" != doctor ]; then
        usage_error "--json is a status and doctor option"
    fi
    if { [ -n "$RUN_ID" ] || [ -n "$WORKFLOW" ]; } && [ "$COMMAND" != claude ]; then
        usage_error "--run and --workflow are claude options"
    fi
    if [ -n "$STATUS_OPT" ] && [ "$COMMAND" != run ]; then
        usage_error "--status is a run option"
    fi
    if [ -n "$RL_RUN_DIR$RL_STEP$RL_EVENT$RL_MESSAGE$RL_LEVEL$RL_DETAIL" ] \
        && [ "$COMMAND" != runlog ]; then
        usage_error "--run-dir, --step, --event, --message, --level, and --detail are runlog options"
    fi
    if [ -n "$CLIENT_OPT" ] && [ "$COMMAND" != install ]; then
        usage_error "--client is an install option"
    fi
    if [ -n "$CLIENT_SPOOL" ] && [ -z "$CLIENT_OPT" ]; then
        usage_error "--spool goes with install --client <host>"
    fi
    if [ -n "$CLIENT_TOKEN_FILE" ] && [ -z "$CLIENT_OPT" ]; then
        usage_error "--token-file goes with install --client <host>"
    fi
    if [ -n "$CT_NAME$CT_SCOPE" ] && [ "$COMMAND" != client-token ]; then
        usage_error "--name and --scope are client-token options"
    fi
    if [ "$COMMAND" = client-token ]; then
        case $CT_SUB in
            '') usage_error "client-token needs new, list, or revoke" ;;
            new | revoke)
                if [ -z "$CT_NAME" ]; then
                    usage_error "client-token $CT_SUB needs --name <name>"
                fi
                ;;
        esac
        if [ -n "$CT_SCOPE" ] && [ "$CT_SUB" != new ]; then
            usage_error "--scope is a client-token new option"
        fi
    fi
    if [ -n "$CLIENT_OPT" ]; then
        check_client_host "$CLIENT_OPT"
        if [ -n "$IMAGE_OPT" ] || [ "$OFFLINE" = 1 ] || [ -n "$TRANSCRIPTS_OPT" ]; then
            usage_error "--image, --offline, and --transcripts do not apply to a client install"
        fi
    fi
    if [ "$COMMAND" = run ]; then
        check_run_arguments
    fi
    if [ "$COMMAND" = runlog ]; then
        check_runlog_arguments
    fi
    detect_platform
    resolve_paths
    set_project
    set_ports
    if [ "$DRY_RUN" = 1 ]; then
        printf 'plan: %s\n' "$COMMAND"
        printf 'platform: %s\n' "$PLATFORM"
    fi
    if [ -n "$CLIENT_OPT" ]; then
        if client_mode && [ -z "$PORTS_OPT" ]; then
            client_load
        fi
        CLIENT_SERVER=$CLIENT_OPT
        cmd_client_install
        return 0
    fi
    if client_mode; then
        client_load
        if [ -n "$PORTS_OPT" ]; then
            usage_error "--ports: re-run install --client <host> --ports ... to change a client's ports"
        fi
        case $COMMAND in
            install)
                CLIENT_SPOOL=''
                if [ -L "$DH/spool" ]; then
                    client_value spool ''
                    CLIENT_SPOOL=$REPLY
                fi
                cmd_client_install
                ;;
            status | doctor) cmd_client_status ;;
            uninstall) cmd_client_uninstall ;;
            claude) cmd_claude "$@" ;;
            notify) cmd_notify ;;
            run) cmd_run ;;
            runlog) cmd_runlog ;;
            sync) cmd_client_sync ;;
            *) client_refuse ;;
        esac
        return 0
    fi
    case $COMMAND in
        install) cmd_install ;;
        upgrade) cmd_upgrade ;;
        uninstall) cmd_uninstall ;;
        up | down | logs) cmd_compose ;;
        status) cmd_status ;;
        doctor | backfill | backup | restore | audit | client-token) cmd_admin ;;
        sync) die "$E_USAGE" "sync is a client command: the stack reads its own runs" ;;
        claude) cmd_claude "$@" ;;
        notify) cmd_notify ;;
        run) cmd_run ;;
        runlog) cmd_runlog ;;
    esac
}

# check_run_arguments: run's sub-command, names, and --status, before any
# path is resolved (a usage error prints no plan).
check_run_arguments() {
    if [ -z "$RUN_SUB" ]; then
        run_usage
    fi
    if [ -z "$RUN_SLUG" ]; then
        usage_error "run $RUN_SUB needs <slug>"
    fi
    check_name "<slug>" "$RUN_SLUG"
    if [ -n "$RUN_RUNID" ]; then
        check_name "<id>" "$RUN_RUNID"
    fi
    case $RUN_SUB in
        open)
            if [ -n "$STATUS_OPT" ] && [ "$STATUS_OPT" != running ]; then
                usage_error "--status: run open takes running only"
            fi
            ;;
        close)
            if [ -z "$RUN_RUNID" ]; then
                usage_error "run close needs <slug> <id>"
            fi
            if [ -n "$STATUS_OPT" ] && ! in_words "$STATUS_OPT" "$RUN_STATUSES"; then
                usage_error "--status: run close takes one of: $RUN_STATUSES"
            fi
            ;;
    esac
}

# check_runlog_arguments: runlog event's options against the ledger contract
# (contracts/event.schema.json), before any path is resolved.
check_runlog_arguments() {
    if [ -z "$RL_SUB" ]; then
        runlog_usage
    fi
    for _ca_pair in "--run-dir=$RL_RUN_DIR" "--step=$RL_STEP" "--event=$RL_EVENT" \
        "--message=$RL_MESSAGE"; do
        if [ -z "${_ca_pair#*=}" ]; then
            usage_error "runlog event needs ${_ca_pair%%=*}"
        fi
    done
    check_path_text --run-dir "$RL_RUN_DIR"
    case $RL_STEP in
        run) ;;
        step-[0-9][0-9]*)
            case ${RL_STEP#step-} in
                *[!0-9]*) usage_error "--step must be run or step-NN (two or more digits)" ;;
            esac
            ;;
        *) usage_error "--step must be run or step-NN (two or more digits)" ;;
    esac
    if ! in_words "$RL_EVENT" "$LEDGER_EVENTS"; then
        usage_error "--event must be one of: $LEDGER_EVENTS"
    fi
    RL_LEVEL=${RL_LEVEL:-info}
    if ! in_words "$RL_LEVEL" "$LEDGER_LEVELS"; then
        usage_error "--level must be one of: $LEDGER_LEVELS"
    fi
    check_text --message "$RL_MESSAGE"
    if [ -n "$RL_DETAIL" ]; then
        check_text --detail "$RL_DETAIL"
        case $RL_DETAIL in
            '{'*'}') ;;
            *) usage_error "--detail must be a JSON object: it starts with { and ends with }" ;;
        esac
    fi
}

main "$@"
