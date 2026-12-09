#!/bin/sh
# crewdash teardown: remove everything a crew-dash install put on this machine,
# on macOS, Linux, and WSL 2 (POSIX sh; also runs under dash and BusyBox sh).
# scripts/teardown.ps1 is its PowerShell twin for Windows: the same options,
# steps, order, and --dry-run plan (contracts/cli.yaml, teardown).
#
#   sh scripts/teardown.sh [options]
#
# "crewdash uninstall --purge" (scripts/setup.sh) backs up the store and then
# removes the services, the named volumes, and the data home. It leaves the
# images and the Claude Code plugin behind, and it needs an intact data home.
# This script runs that purge and finishes the job, in this order, after one
# typed "yes":
#   1. the store: when the project's volumes exist, the purge above, which
#      takes the backup (--no-backup skips the purge and its backup);
#   2. a sweep of every container, network, and volume still labelled with the
#      Compose project, so an install whose data home is broken or gone is
#      removed too;
#   3. the data home, refused when it holds entries a data home never has;
#      backups/ moves aside to <data home>.backups-<stamp> first and carries
#      the audit public key (keys/), so the kept audit copies stay verifiable
#      with the admin task "audit-verify --public-key";
#   4. the images: <project>:local, <project>:rollback, an app image pulled
#      with --image, and, when no other crew-dash install is left, the pinned
#      stack images in docker/images.lock; an image a container still uses is
#      kept, and the summary names it;
#   5. for the default project only, the crewdash-hooks plugin and the
#      crew-dash marketplace, through the claude command.
# A final probe checks that each removed item is gone. The script edits no
# file it did not create, so it lists the rest for you: a telemetry block in
# ~/.claude/settings.json, PATH lines in shell profiles, a running "crewdash
# notify", the test images, and other crew-dash installs.
#
# Options: --data-home <dir>, --project <name>, --no-backup, --keep-images,
#   --keep-plugin, --yes, --dry-run, -h | --help.
#
# The data home is --data-home, else CREWDASH_HOME, else ~/.crewdash. The
# project is --project, else the data home's rendered CREWDASH_PROJECT, else
# the CREWDASH_PROJECT variable, else crewdash (the order setup.sh uses).
#
# --dry-run prints the plan on stdout: the read-only probes, which still run,
# then one command per line, with host paths as placeholders (<DATA_HOME>,
# <SETUP>, <STAMP>). Nothing is removed. The purge shows as one shell-neutral
# "exec: <SETUP> uninstall --purge --yes ..." line, so both twins print the
# same plan. Docker format strings quote label names with backticks (Go raw
# strings): Windows PowerShell 5.1 mangles double quotes inside arguments.
#
# Exit codes (the meanings follow contracts/cli.yaml): 0 removed, or nothing
# to remove; 1 a step failed (the summary lists what remains); 2 usage error;
# 3 refused (store volumes that cannot be backed up, or a data home with
# entries a data home never has); 4 Docker unreachable; 9 aborted.

set -eu

DEFAULT_PROJECT=crewdash
PLUGIN_ID=crewdash-hooks@crew-dash
MARKETPLACE=crew-dash
PUBLIC_KEY=keys/audit_ed25519.pub.pem
# The top-level entries of a data home (src/crewdash/admin/render.py DATA_DIRS
# and the files beside them), plus the folder files macOS and Windows Explorer
# write; any other entry stops the removal.
DATA_HOME_ENTRIES="crewdash.yaml claude.env bin compose plugin spool watermarks audit keys backups logs .DS_Store desktop.ini"
# Development images: listed, never removed.
DEV_IMAGES="crewdash-test:local crewdash-fresh-harness:local"
# Shell startup files, relative to HOME, searched for a PATH line.
PROFILES=".profile .bashrc .bash_profile .zshrc .zprofile .zshenv .config/fish/config.fish"
NL='
'
TAB=$(printf '\t')

E_FAIL=1
E_USAGE=2
E_REFUSED=3
E_DOCKER=4
E_ABORTED=9

# --------------------------------------------------------------- messages

say() {
    printf '%s\n' "$*" >&2
}

die() {
    _code=$1
    shift
    say "crewdash teardown: $*"
    exit "$_code"
}

step() {
    if [ "$DRY_RUN" = 0 ]; then
        say "==> $*"
    fi
}

usage() {
    cat <<'EOF'
usage: sh scripts/teardown.sh [options]

Remove everything a crew-dash install put on this machine: the Compose
project's containers, networks, and volumes (after a store backup), the data
home (its backups are kept beside it), the app and stack images, and the
Claude Code plugin and marketplace. It asks for a typed yes first.

options:
  --data-home <dir>  data home (default: $CREWDASH_HOME, else ~/.crewdash)
  --project <name>   Compose project (default: the data home's, else crewdash)
  --no-backup        skip the store backup (a store that cannot start, or
                     volumes whose data home is gone)
  --keep-images      leave every image in place
  --keep-plugin      leave the Claude Code plugin and marketplace in place
  --yes              skip the typed yes
  --dry-run          print the plan; change nothing
  -h, --help         print this help
EOF
}

usage_error() {
    say "crewdash teardown: $*"
    say "run 'sh scripts/teardown.sh --help' for usage"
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
    for _pc_arg in "$@"; do
        placeholders "$_pc_arg"
        _pc_shown=$REPLY
        case $_pc_shown in
            '' | *' '*) _pc_shown="'$_pc_shown'" ;;
        esac
        _pc_line="${_pc_line:+$_pc_line }$_pc_shown"
    done
    printf '%s\n' "$_pc_line"
}

# plan_text <text>: print a plan line that is not a command (file:, note:).
plan_text() {
    if [ "$DRY_RUN" = 1 ]; then
        placeholders "$1"
        printf '%s\n' "$REPLY"
    fi
}

# Every call reads stdin from /dev/null, so none of them can consume the typed
# confirmation.

# probe <command...>: a read-only call, also run in a dry run; stdout lands in
# PROBE_OUT.
probe() {
    if [ "$DRY_RUN" = 1 ]; then
        plan_cmd "$@"
    fi
    PROBE_OUT=''
    if PROBE_OUT=$("$@" 2>/dev/null </dev/null); then
        return 0
    else
        return $?
    fi
}

# act <command...>: a call that changes something; printed only in a dry run.
act() {
    if [ "$DRY_RUN" = 1 ]; then
        plan_cmd "$@"
        return 0
    fi
    "$@" </dev/null
}

# ------------------------------------------------------------- helpers

# join_lines <text>: the non-empty lines joined by single spaces; result in
# REPLY. Docker names and image refs never hold whitespace or glob
# characters, so the joined lists below are expanded unquoted on purpose.
join_lines() {
    REPLY=''
    while IFS= read -r _jl; do
        if [ -n "$_jl" ]; then
            REPLY="${REPLY:+$REPLY }$_jl"
        fi
    done <<EOF
$1
EOF
}

# has_word <list> <word>: whether a space-separated list holds the word.
has_word() {
    case " $1 " in
        *" $2 "*) return 0 ;;
    esac
    return 1
}

FAILURES=''

fail_note() {
    FAILURES="$FAILURES  - $*$NL"
}

LEFT=''

left_note() {
    LEFT="$LEFT  - $*$NL"
}

need_value() {
    if [ "$#" -lt 2 ] || [ -z "$2" ]; then
        usage_error "$1 needs a value"
    fi
}

# abspath <path>: absolute, physical when the path exists, no trailing slash;
# result in REPLY.
abspath() {
    case $1 in
        /*) REPLY=$1 ;;
        *) REPLY=$(pwd -P)/$1 ;;
    esac
    if [ -d "$REPLY" ]; then
        REPLY=$(CDPATH='' cd -- "$REPLY" && pwd -P)
    fi
    while :; do
        case $REPLY in
            ?*/) REPLY=${REPLY%/} ;;
            *) break ;;
        esac
    done
}

# digest_ref <ref>: name:tag@digest -> name@digest, the form Docker Desktop's
# image store finds (see digest_ref in scripts/setup.sh); result in REPLY.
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

# ------------------------------------------------------------ settings

resolve_paths() {
    SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
    if [ -n "$DATA_HOME_OPT" ]; then
        _dh=$DATA_HOME_OPT
    elif [ -n "${CREWDASH_HOME:-}" ]; then
        _dh=$CREWDASH_HOME
    else
        _dh=${HOME:?HOME is not set}/.crewdash
    fi
    case $_dh in
        *"$NL"* | *"$TAB"* | *,*)
            usage_error "--data-home: paths with a newline, tab, or comma are not supported"
            ;;
    esac
    abspath "$_dh"
    DH=$REPLY
    _home_real=${HOME:-/}
    if [ -d "$_home_real" ]; then
        _home_real=$(CDPATH='' cd -- "$_home_real" && pwd -P)
    fi
    case $DH in
        / | "${HOME:-/}" | "$_home_real") die "$E_USAGE" "refusing data home $DH" ;;
    esac
    # The purge runs the checkout's setup script, else the data home's
    # installed copy of it.
    SETUP=''
    if [ -f "$SCRIPT_DIR/setup.sh" ]; then
        SETUP=$SCRIPT_DIR/setup.sh
    elif [ -f "$DH/bin/crewdash" ]; then
        SETUP=$DH/bin/crewdash
    fi
    REPO_LOCK=''
    if [ -f "$SCRIPT_DIR/../docker/images.lock" ]; then
        REPO_LOCK=$SCRIPT_DIR/../docker/images.lock
    fi
}

set_project() {
    PROJECT=$PROJECT_OPT
    if [ -z "$PROJECT" ]; then
        env_value CREWDASH_PROJECT "${CREWDASH_PROJECT:-$DEFAULT_PROJECT}"
        PROJECT=$REPLY
    fi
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
    # The named volumes docker/compose.yaml declares for the project.
    NAMED_VOLUMES="${PROJECT}_clickhouse ${PROJECT}_clickhouse_logs ${PROJECT}_otelcol"
    env_value CREWDASH_PORT_OTLP_GRPC 4317
    PORT_OTLP_GRPC=$REPLY
    env_value CREWDASH_IMAGE ''
    APP_IMAGE=$REPLY
}

# ------------------------------------------------------------- inventory

require_docker() {
    if ! command -v docker >/dev/null 2>&1; then
        die "$E_DOCKER" "the docker command was not found; Docker is needed to find" \
            "and remove the stack"
    fi
    if ! probe docker info --format '{{.ServerVersion}}'; then
        die "$E_DOCKER" "Docker is not reachable; start Docker (Desktop) and try again"
    fi
}

find_containers() {
    if ! probe docker ps --all --filter "label=com.docker.compose.project=$PROJECT" \
        --format '{{.Names}}'; then
        die "$E_FAIL" "docker ps failed"
    fi
    join_lines "$PROBE_OUT"
    CONTAINERS=$REPLY
}

find_networks() {
    if ! probe docker network ls --filter "label=com.docker.compose.project=$PROJECT" \
        --format '{{.Name}}'; then
        die "$E_FAIL" "docker network ls failed"
    fi
    join_lines "$PROBE_OUT"
    NETWORKS=$REPLY
}

# find_volumes: the project's named volumes, and any volume labelled with it.
find_volumes() {
    if ! probe docker volume ls \
        --format '{{.Name}}|{{.Label `com.docker.compose.project`}}'; then
        die "$E_FAIL" "docker volume ls failed"
    fi
    VOLUME_ROWS=$PROBE_OUT
    VOLUMES=''
    while IFS='|' read -r _fv_name _fv_project; do
        if [ -z "$_fv_name" ]; then
            continue
        fi
        if has_word "$NAMED_VOLUMES" "$_fv_name" || [ "$_fv_project" = "$PROJECT" ]; then
            VOLUMES="${VOLUMES:+$VOLUMES }$_fv_name"
        fi
    done <<EOF
$PROBE_OUT
EOF
}

add_install() {
    case "$OTHER_INSTALLS$NL" in
        *"$NL$1|"*) return 0 ;;
    esac
    OTHER_INSTALLS="$OTHER_INSTALLS$NL$1|$2"
}

# find_installs: the other crew-dash projects on this machine, as
# "<NL>project|data home" lines: a project with a sealer container (a service
# only crew-dash has; its working folder is <data home>/compose), or a stopped
# one with a <project>_otelcol volume (its data home is unknown then).
find_installs() {
    if ! probe docker ps --all --filter label=com.docker.compose.service=sealer \
        --format '{{.Label `com.docker.compose.project`}}|{{.Label `com.docker.compose.project.working_dir`}}'; then
        die "$E_FAIL" "docker ps failed"
    fi
    OTHER_INSTALLS=''
    while IFS='|' read -r _fn_project _fn_dir; do
        if [ -n "$_fn_project" ] && [ "$_fn_project" != "$PROJECT" ]; then
            add_install "$_fn_project" "${_fn_dir%/compose}"
        fi
    done <<EOF
$PROBE_OUT
EOF
    while IFS='|' read -r _fn_name _fn_project; do
        if [ -n "$_fn_project" ] && [ "$_fn_project" != "$PROJECT" ] \
            && [ "$_fn_name" = "${_fn_project}_otelcol" ]; then
            add_install "$_fn_project" ''
        fi
    done <<EOF
$VOLUME_ROWS
EOF
}

# lock_refs <images.lock>: name@digest of every stack image; result in REPLY.
lock_refs() {
    REPLY=''
    if [ -z "$1" ] || [ ! -f "$1" ]; then
        return 0
    fi
    _lr_lines=$(awk '
        function flush() {
            if (image != "" && digest != "") print image "@" digest
            image = ""
            digest = ""
        }
        /^[^ #]/ { if (section == "stack:") flush(); section = $1; next }
        section != "stack:" { next }
        /^  [^ ]/ { flush(); next }
        $1 == "image:" { image = $2 }
        $1 == "digest:" { digest = $2 }
        END { if (section == "stack:") flush() }' "$1")
    join_lines "$_lr_lines"
}

add_candidate() {
    if [ -n "$1" ] && ! has_word "$CANDIDATES" "$1"; then
        CANDIDATES="${CANDIDATES:+$CANDIDATES }$1"
    fi
}

# find_images: the images of this install that are present. The pinned stack
# images belong to every crew-dash install, so they go only with the last one
# (the python base has no container to keep it). The data home's images.lock
# pins what is installed; the checkout's may be newer.
find_images() {
    IMAGES=''
    if [ "$KEEP_IMAGES" = 1 ]; then
        return 0
    fi
    CANDIDATES=''
    add_candidate "$PROJECT:local"
    add_candidate "$PROJECT:rollback"
    if [ -n "$APP_IMAGE" ]; then
        digest_ref "$APP_IMAGE"
        add_candidate "$REPLY"
    fi
    if [ -z "$OTHER_INSTALLS" ]; then
        for _fi_lock in "$DH/compose/images.lock" "$REPO_LOCK"; do
            lock_refs "$_fi_lock"
            for _fi_ref in $REPLY; do
                add_candidate "$_fi_ref"
            done
        done
    fi
    for _fi_ref in $CANDIDATES; do
        if probe docker image inspect --format '{{.Id}}' "$_fi_ref"; then
            IMAGES="${IMAGES:+$IMAGES }$_fi_ref"
        fi
    done
}

find_dev_images() {
    DEV_FOUND=''
    for _fd_ref in $DEV_IMAGES; do
        if probe docker image inspect --format '{{.Id}}' "$_fd_ref"; then
            DEV_FOUND="${DEV_FOUND:+$DEV_FOUND }$_fd_ref"
        fi
    done
}

# claude_lists: PLUGIN_LISTED and MARKET_LISTED from the claude command.
claude_lists() {
    PLUGIN_LISTED=0
    MARKET_LISTED=0
    if ! probe claude plugin list --json; then
        die "$E_FAIL" "claude plugin list failed; pass --keep-plugin to leave the" \
            "plugin alone"
    fi
    case $PROBE_OUT in
        *"\"$PLUGIN_ID\""*) PLUGIN_LISTED=1 ;;
    esac
    if ! probe claude plugin marketplace list --json; then
        die "$E_FAIL" "claude plugin marketplace list failed; pass --keep-plugin to" \
            "leave the marketplace alone"
    fi
    if printf '%s\n' "$PROBE_OUT" \
        | grep -Eq "\"name\"[[:space:]]*:[[:space:]]*\"$MARKETPLACE\""; then
        MARKET_LISTED=1
    fi
}

# find_plugin: the plugin and marketplace, for the default project only (a
# drill's intake is not the one the plugin posts to).
find_plugin() {
    PLUGIN_FOUND=0
    MARKET_FOUND=0
    CLAUDE_MISSING=0
    if [ "$PROJECT" != "$DEFAULT_PROJECT" ] || [ "$KEEP_PLUGIN" = 1 ]; then
        return 0
    fi
    if ! command -v claude >/dev/null 2>&1; then
        CLAUDE_MISSING=1
        return 0
    fi
    claude_lists
    PLUGIN_FOUND=$PLUGIN_LISTED
    MARKET_FOUND=$MARKET_LISTED
}

# check_data_home: DH_STATE is absent, installed (Compose files and .env), or
# partial. Refuses a folder that holds anything a data home never has, or none
# of the files every install step from the first one writes.
check_data_home() {
    DH_STATE=absent
    if [ ! -e "$DH" ] && [ ! -L "$DH" ]; then
        return 0
    fi
    if [ -L "$DH" ] || [ ! -d "$DH" ]; then
        die "$E_REFUSED" "refusing $DH: it is not a folder"
    fi
    _cd_foreign=''
    _cd_count=0
    for _cd_entry in "$DH"/* "$DH"/.[!.]* "$DH"/..?*; do
        if [ ! -e "$_cd_entry" ] && [ ! -L "$_cd_entry" ]; then
            continue
        fi
        _cd_count=$((_cd_count + 1))
        _cd_name=${_cd_entry##*/}
        if ! has_word "$DATA_HOME_ENTRIES" "$_cd_name"; then
            _cd_foreign="${_cd_foreign:+$_cd_foreign, }$_cd_name"
        fi
    done
    if [ -n "$_cd_foreign" ]; then
        die "$E_REFUSED" "refusing to remove $DH: it holds $_cd_foreign, which a" \
            "crew-dash data home never has; move them out, or pass the right --data-home"
    fi
    if [ "$_cd_count" -gt 0 ] && [ ! -f "$DH/compose/images.lock" ] \
        && [ ! -f "$DH/compose/compose.yaml" ] && [ ! -f "$DH/crewdash.yaml" ] \
        && [ ! -f "$DH/claude.env" ]; then
        die "$E_REFUSED" "refusing to remove $DH: it has none of crewdash.yaml," \
            "claude.env, compose/compose.yaml, or compose/images.lock"
    fi
    if [ -f "$DH/compose/compose.yaml" ] && [ -f "$DH/compose/.env" ]; then
        DH_STATE=installed
    else
        DH_STATE=partial
    fi
}

inventory() {
    find_containers
    find_networks
    find_volumes
    find_installs
    check_data_home
    find_images
    find_dev_images
    find_plugin
}

# decide: PURGE is 1 when the store volumes exist and get a backup through
# "crewdash uninstall --purge"; without a way to take it, refuse.
decide() {
    PURGE=0
    if [ -z "$VOLUMES" ] || [ "$NO_BACKUP" = 1 ]; then
        return 0
    fi
    if [ "$DH_STATE" != installed ]; then
        die "$E_REFUSED" "the store volumes ($VOLUMES) exist, but $DH has no Compose" \
            "files to back them up with; pass --no-backup to delete them without a backup"
    fi
    if [ -z "$SETUP" ]; then
        die "$E_REFUSED" "no setup script to take the store backup (scripts/setup.sh" \
            "beside this script, or $DH/bin/crewdash); pass --no-backup to delete" \
            "the store without a backup"
    fi
    PURGE=1
}

nothing_found() {
    [ -z "$CONTAINERS" ] && [ -z "$NETWORKS" ] && [ -z "$VOLUMES" ] \
        && [ "$DH_STATE" = absent ] && [ -z "$IMAGES" ] \
        && [ "$PLUGIN_FOUND" = 0 ] && [ "$MARKET_FOUND" = 0 ]
}

show_row() {
    if [ -n "$2" ]; then
        say "  $(printf '%-12s' "$1") $2"
    fi
}

show_inventory() {
    say "crewdash teardown: project $PROJECT, data home $DH"
    say "This removes:"
    show_row containers "$CONTAINERS"
    show_row networks "$NETWORKS"
    if [ "$PURGE" = 1 ]; then
        show_row volumes "$VOLUMES (crewdash uninstall --purge backs up the store first)"
    elif [ -n "$VOLUMES" ]; then
        show_row volumes "$VOLUMES (no backup: --no-backup)"
    fi
    if [ "$DH_STATE" != absent ]; then
        if [ -d "$DH/backups" ]; then
            show_row "data home" "$DH (its backups move to $DH.backups-$STAMP)"
        else
            show_row "data home" "$DH"
        fi
    fi
    show_row images "$IMAGES"
    if [ "$PLUGIN_FOUND" = 1 ]; then
        show_row plugin "$PLUGIN_ID (Claude Code)"
    fi
    if [ "$MARKET_FOUND" = 1 ]; then
        show_row marketplace "$MARKETPLACE (Claude Code)"
    fi
}

confirm() {
    if [ "$YES" = 1 ]; then
        plan_text "confirm: skipped by the yes option"
        return 0
    fi
    if [ "$DRY_RUN" = 1 ]; then
        plan_text "confirm: type yes to remove everything listed"
        return 0
    fi
    printf 'Type yes to remove everything listed above: ' >&2
    _answer=''
    read -r _answer || true
    if [ "$_answer" != yes ]; then
        die "$E_ABORTED" "aborted; nothing was removed"
    fi
}

# --------------------------------------------------------------- removal

# keep_public_key: copy the audit public key into backups/keys/, which restore
# and backup retention ignore (they take only <stamp> folders), so the purge or
# the move below carries it out with the backups. The private key stays behind.
keep_public_key() {
    if [ ! -f "$DH/$PUBLIC_KEY" ] || [ ! -d "$DH/backups" ]; then
        return 0
    fi
    plan_text "file: copy $DH/$PUBLIC_KEY $DH/backups/$PUBLIC_KEY"
    if [ "$DRY_RUN" = 0 ]; then
        mkdir -p "$DH/backups/keys"
        cp "$DH/$PUBLIC_KEY" "$DH/backups/$PUBLIC_KEY"
    fi
}

backup_dirs() {
    for _bd in "$DH".backups-*; do
        if [ -d "$_bd" ]; then
            printf '%s\n' "$_bd"
        fi
    done
}

KEPT_BACKUPS=''

purge_step() {
    if [ "$PURGE" = 0 ]; then
        return 0
    fi
    step "back up the store, then purge (crewdash uninstall --purge)"
    keep_public_key
    if [ "$DRY_RUN" = 1 ]; then
        plan_text "exec: $SETUP uninstall --purge --yes --data-home $DH --project $PROJECT"
        KEPT_BACKUPS=$DH.backups-$STAMP
        return 0
    fi
    _ps_before=$(backup_dirs)
    if ! sh "$SETUP" uninstall --purge --yes --data-home "$DH" --project "$PROJECT" \
        </dev/null; then
        die "$E_FAIL" "the purge failed (see above), so nothing else was removed; fix" \
            "the cause and rerun, or pass --no-backup to remove the store without a backup"
    fi
    while IFS= read -r _ps_dir; do
        if [ -z "$_ps_dir" ]; then
            continue
        fi
        case "$NL$_ps_before$NL" in
            *"$NL$_ps_dir$NL"*) ;;
            *) KEPT_BACKUPS=$_ps_dir ;;
        esac
    done <<EOF
$(backup_dirs)
EOF
}

# sweep_step: what the purge left, or with no purge, everything the inventory
# found. A failure stops here: the data home still holds what a rerun needs.
sweep_step() {
    if [ "$PURGE" = 1 ]; then
        if [ "$DRY_RUN" = 1 ]; then
            plan_text "note: then remove any container, network, or volume the purge left with the label com.docker.compose.project=$PROJECT"
            return 0
        fi
        find_containers
        find_networks
        find_volumes
    fi
    if [ -z "$CONTAINERS$NETWORKS$VOLUMES" ]; then
        return 0
    fi
    step "remove the project's containers, networks, and volumes"
    # Each call's own status is not the verdict: the probes below decide what
    # remains, and Docker has printed the reason of any failure.
    if [ -n "$CONTAINERS" ]; then
        act docker rm --force --volumes $CONTAINERS || true
    fi
    if [ -n "$NETWORKS" ]; then
        act docker network rm $NETWORKS || true
    fi
    if [ -n "$VOLUMES" ]; then
        act docker volume rm $VOLUMES || true
    fi
    if [ "$DRY_RUN" = 1 ]; then
        return 0
    fi
    find_containers
    find_networks
    find_volumes
    if [ -n "$CONTAINERS$NETWORKS$VOLUMES" ]; then
        _ss_msg="could not remove:${CONTAINERS:+ containers $CONTAINERS;}"
        _ss_msg="$_ss_msg${NETWORKS:+ networks $NETWORKS;}${VOLUMES:+ volumes $VOLUMES;}"
        if [ -n "$KEPT_BACKUPS" ]; then
            _ss_msg="$_ss_msg the store backup is in $KEPT_BACKUPS, so rerun with --no-backup"
        else
            _ss_msg="$_ss_msg nothing else was removed; fix the cause and rerun"
        fi
        die "$E_FAIL" "$_ss_msg"
    fi
}

data_home_step() {
    if [ "$PURGE" = 1 ] && [ "$DRY_RUN" = 1 ]; then
        return 0
    fi
    if [ "$DH_STATE" = absent ] || { [ "$DRY_RUN" = 0 ] && [ ! -e "$DH" ]; }; then
        return 0
    fi
    step "remove the data home"
    if [ -d "$DH/backups" ]; then
        keep_public_key
        _dh_target=$DH.backups-$STAMP
        plan_text "file: move $DH/backups $_dh_target"
        if [ "$DRY_RUN" = 0 ]; then
            if [ -e "$_dh_target" ]; then
                die "$E_FAIL" "$_dh_target already exists; rerun in a second"
            fi
            mv "$DH/backups" "$_dh_target"
        fi
        KEPT_BACKUPS=$_dh_target
    fi
    plan_text "file: remove $DH"
    if [ "$DRY_RUN" = 0 ] && ! rm -rf "$DH"; then
        fail_note "the data home $DH could not be removed (see above)"
    fi
}

REMOVED_IMAGES=''
IMAGES_IN_USE=''

images_step() {
    if [ -z "$IMAGES" ]; then
        return 0
    fi
    step "remove the images"
    for _is_ref in $IMAGES; do
        if [ "$DRY_RUN" = 0 ]; then
            if ! probe docker ps --all --filter "ancestor=$_is_ref" --format '{{.Names}}'; then
                fail_note "image $_is_ref: docker ps failed, so it was not removed"
                continue
            fi
            if [ -n "$PROBE_OUT" ]; then
                join_lines "$PROBE_OUT"
                IMAGES_IN_USE="$IMAGES_IN_USE$_is_ref (used by $REPLY)$NL"
                continue
            fi
        fi
        if act docker image rm "$_is_ref"; then
            REMOVED_IMAGES="${REMOVED_IMAGES:+$REMOVED_IMAGES }$_is_ref"
        else
            fail_note "image $_is_ref: docker image rm failed (see above)"
        fi
    done
}

PLUGIN_REMOVED=0
MARKET_REMOVED=0

plugin_step() {
    if [ "$PLUGIN_FOUND" = 0 ] && [ "$MARKET_FOUND" = 0 ]; then
        return 0
    fi
    step "remove the Claude Code plugin and marketplace"
    if [ "$PLUGIN_FOUND" = 1 ]; then
        if act claude plugin uninstall "$PLUGIN_ID"; then
            PLUGIN_REMOVED=1
        else
            fail_note "claude plugin uninstall $PLUGIN_ID failed (see above)"
        fi
    fi
    if [ "$MARKET_FOUND" = 1 ]; then
        if act claude plugin marketplace remove "$MARKETPLACE"; then
            MARKET_REMOVED=1
        else
            fail_note "claude plugin marketplace remove $MARKETPLACE failed (see above)"
        fi
    fi
}

# verify_step: each item a step reported removed is gone.
verify_step() {
    if [ "$DRY_RUN" = 1 ]; then
        return 0
    fi
    if [ -e "$DH" ]; then
        case $FAILURES in
            *"$DH could not be removed"*) ;;
            *) fail_note "the data home $DH is still there" ;;
        esac
    fi
    for _vs_ref in $REMOVED_IMAGES; do
        if probe docker image inspect --format '{{.Id}}' "$_vs_ref"; then
            fail_note "image $_vs_ref is still there"
        fi
    done
    if [ "$PLUGIN_REMOVED" = 1 ] || [ "$MARKET_REMOVED" = 1 ]; then
        claude_lists
        if [ "$PLUGIN_REMOVED" = 1 ] && [ "$PLUGIN_LISTED" = 1 ]; then
            fail_note "the plugin $PLUGIN_ID is still installed, probably in a" \
                "project scope: run claude plugin uninstall $PLUGIN_ID --scope" \
                "project (or local) in that project"
        fi
        if [ "$MARKET_REMOVED" = 1 ] && [ "$MARKET_LISTED" = 1 ]; then
            fail_note "the marketplace $MARKETPLACE is still configured"
        fi
    fi
}

# ------------------------------------------------------------- the rest

# report_profiles: shell startup files that put the data home's bin on PATH.
report_profiles() {
    _rp_rel=''
    case $DH in
        "${HOME:-/}"/*) _rp_rel=${DH#"$HOME"/} ;;
    esac
    for _rp_file in $PROFILES; do
        _rp_path=$HOME/$_rp_file
        if [ ! -f "$_rp_path" ]; then
            continue
        fi
        if [ -n "$_rp_rel" ]; then
            set -- -e "$DH/bin" -e "\$HOME/$_rp_rel/bin" -e "~/$_rp_rel/bin"
        else
            set -- -e "$DH/bin"
        fi
        _rp_lines=$(grep -nF "$@" "$_rp_path" | cut -d: -f1)
        join_lines "$_rp_lines"
        if [ -n "$REPLY" ]; then
            left_note "$_rp_path (line $REPLY) puts $DH/bin on PATH; delete that line"
        fi
    done
}

report_settings() {
    _rs_file=$HOME/.claude/settings.json
    if [ -f "$_rs_file" ] \
        && grep -Eq "(127\.0\.0\.1|localhost):$PORT_OTLP_GRPC([^0-9]|\$)" "$_rs_file"; then
        left_note "$_rs_file still sends Claude Code telemetry to port" \
            "$PORT_OTLP_GRPC: delete CLAUDE_CODE_ENABLE_TELEMETRY and the OTEL_*" \
            "variables from its env block (docs/INSTALL.md, Collection modes)"
    fi
}

report_notify() {
    if _rn_ps=$(ps -A -o pid= -o args= 2>/dev/null); then
        :
    elif _rn_ps=$(ps -o pid,args 2>/dev/null); then
        :
    else
        left_note "could not list processes to look for a running crewdash notify"
        return 0
    fi
    _rn_pids=$(printf '%s\n' "$_rn_ps" \
        | grep -F -e "$DH/bin/crewdash notify" -e "setup.sh notify" \
        | awk '{ print $1 }')
    join_lines "$_rn_pids"
    if [ -n "$REPLY" ]; then
        left_note "crewdash notify is still running (PID $REPLY); stop it with: kill $REPLY"
    fi
}

report_installs() {
    while IFS='|' read -r _ri_project _ri_dir; do
        if [ -z "$_ri_project" ]; then
            continue
        fi
        if [ -n "$_ri_dir" ]; then
            left_note "another crew-dash install: project $_ri_project, data home" \
                "$_ri_dir; remove it with: sh scripts/teardown.sh --project" \
                "$_ri_project --data-home $_ri_dir"
        else
            left_note "another crew-dash install: project $_ri_project (stopped);" \
                "remove it with: sh scripts/teardown.sh --project $_ri_project" \
                "--data-home <its data home>"
        fi
    done <<EOF
$OTHER_INSTALLS
EOF
    if [ -n "$OTHER_INSTALLS" ] && [ "$KEEP_IMAGES" = 0 ]; then
        left_note "the pinned stack images (docker/images.lock) are kept for the" \
            "other crew-dash installs; the last teardown removes them"
    fi
}

report_left() {
    if [ -n "$KEPT_BACKUPS" ]; then
        left_note "backups kept in $KEPT_BACKUPS (audit public key in its keys/" \
            "folder); delete it when you no longer need it"
    fi
    for _rl_dir in "$DH".backups-*; do
        if [ -d "$_rl_dir" ] && [ "$_rl_dir" != "$KEPT_BACKUPS" ]; then
            left_note "older backups kept in $_rl_dir"
        fi
    done
    while IFS= read -r _rl_line; do
        if [ -n "$_rl_line" ]; then
            left_note "image $_rl_line kept: a container still uses it"
        fi
    done <<EOF
$IMAGES_IN_USE
EOF
    for _rl_ref in $DEV_FOUND; do
        left_note "test image $_rl_ref; remove it with: docker image rm $_rl_ref"
    done
    if [ "$KEEP_IMAGES" = 1 ]; then
        left_note "images kept (--keep-images)"
    fi
    if [ "$PROJECT" = "$DEFAULT_PROJECT" ] && [ "$KEEP_PLUGIN" = 1 ]; then
        left_note "Claude Code plugin and marketplace kept (--keep-plugin)"
    fi
    if [ "$CLAUDE_MISSING" = 1 ]; then
        left_note "claude is not on PATH, so the plugin was not checked; if you" \
            "installed it: claude plugin uninstall $PLUGIN_ID, then claude plugin" \
            "marketplace remove $MARKETPLACE"
    fi
    report_settings
    report_profiles
    report_notify
    report_installs
    if [ -n "$LEFT" ]; then
        say "Left in place (this script does not remove these):"
        printf '%s' "$LEFT" >&2
    fi
}

# ------------------------------------------------------------------ main

DATA_HOME_OPT=''
PROJECT_OPT=''
NO_BACKUP=0
KEEP_IMAGES=0
KEEP_PLUGIN=0
YES=0
DRY_RUN=0

main() {
    while [ "$#" -gt 0 ]; do
        case $1 in
            -h | --help)
                usage
                exit 0
                ;;
            --data-home)
                need_value "$@"
                DATA_HOME_OPT=$2
                shift
                ;;
            --data-home=*)
                DATA_HOME_OPT=${1#*=}
                need_value --data-home "$DATA_HOME_OPT"
                ;;
            --project)
                need_value "$@"
                PROJECT_OPT=$2
                shift
                ;;
            --project=*)
                PROJECT_OPT=${1#*=}
                need_value --project "$PROJECT_OPT"
                ;;
            --no-backup) NO_BACKUP=1 ;;
            --keep-images) KEEP_IMAGES=1 ;;
            --keep-plugin) KEEP_PLUGIN=1 ;;
            --yes) YES=1 ;;
            --dry-run) DRY_RUN=1 ;;
            *) usage_error "unknown option: $1" ;;
        esac
        shift
    done
    resolve_paths
    set_project
    STAMP=$(date -u +%Y%m%dT%H%M%SZ)
    ph_add "$DH" '<DATA_HOME>'
    ph_add "$SETUP" '<SETUP>'
    ph_add "$STAMP" '<STAMP>'
    ph_sort
    if [ "$DRY_RUN" = 1 ]; then
        printf 'plan: teardown\n'
    fi
    require_docker
    inventory
    if nothing_found; then
        say "crewdash teardown: nothing to remove for project $PROJECT" \
            "(data home $DH)"
        report_left
        plan_text "plan: end"
        return 0
    fi
    decide
    show_inventory
    confirm
    purge_step
    sweep_step
    data_home_step
    images_step
    plugin_step
    verify_step
    report_left
    plan_text "plan: end"
    if [ -n "$FAILURES" ]; then
        say "crewdash teardown: incomplete; still to fix:"
        printf '%s' "$FAILURES" >&2
        exit "$E_FAIL"
    fi
    if [ "$DRY_RUN" = 0 ]; then
        say "crew-dash is removed."
    fi
}

main "$@"
