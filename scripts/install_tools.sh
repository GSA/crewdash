#!/bin/sh
# install_tools.sh: check, and install, the host tools needed for reliable
# and safe tmux session watching.
#
# This script is independent of the crew-dash stack install. It does not
# start Docker, write a data home, or change shell profiles.
#
#   sh scripts/install_tools.sh [--check] [--dry-run] [--prefix <dir>]
#
#   --check       report what is present or missing; install nothing
#   --dry-run     print the install commands; install nothing
#   --prefix dir  where a user-local tmux is installed (default ~/.local)
#
# Tools:
#   python3   required to run the watcher (3.9 or newer)
#   tmux      required to watch a session
#   curl      optional; used only when a webhook file is configured
#
# Exit codes: 0 every required tool is present; 1 a required tool is still
# missing after the install attempt, or an install failed; 2 usage error.

set -eu

CHECK=0
DRY_RUN=0
PREFIX="${HOME:?HOME is not set}/.local"

usage() {
    sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
}

while [ "$#" -gt 0 ]; do
    case $1 in
        --check) CHECK=1 ;;
        --dry-run) DRY_RUN=1 ;;
        --prefix)
            if [ "$#" -lt 2 ] || [ -z "$2" ]; then
                echo "install_tools.sh: --prefix needs a directory" >&2
                exit 2
            fi
            PREFIX=$2
            shift
            ;;
        --prefix=*) PREFIX=${1#*=} ;;
        -h | --help)
            usage
            exit 0
            ;;
        *)
            echo "install_tools.sh: unknown argument: $1" >&2
            exit 2
            ;;
    esac
    shift
done

say() { printf '%s\n' "$*"; }

have() { command -v "$1" >/dev/null 2>&1; }

python_ok() {
    have python3 || return 1
    python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)'
}

tmux_bin() {
    if have tmux; then
        command -v tmux
        return 0
    fi
    if [ -x "$PREFIX/bin/tmux" ]; then
        printf '%s\n' "$PREFIX/bin/tmux"
        return 0
    fi
    if [ -x "${HOME}/.local/bin/tmux" ]; then
        printf '%s\n' "${HOME}/.local/bin/tmux"
        return 0
    fi
    return 1
}

report() {
    _missing=0
    if python_ok; then
        say "ok: python3 $(python3 -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])')"
    elif have python3; then
        say "missing: python3 is older than 3.9"
        _missing=1
    else
        say "missing: python3"
        _missing=1
    fi
    if _tmux=$(tmux_bin); then
        say "ok: tmux $_tmux ($("$_tmux" -V 2>/dev/null || echo version unknown))"
    else
        say "missing: tmux"
        _missing=1
    fi
    if have curl; then
        say "ok: curl (optional, for webhook alerts)"
    else
        say "note: curl is not installed (optional, only for webhook alerts)"
    fi
    return "$_missing"
}

pkg_install() {
    # Install named packages with the platform package manager.
    # Never uses sudo unless it can run without a password.
    if [ "$(uname -s)" = Darwin ] && have brew; then
        if [ "$DRY_RUN" = 1 ]; then
            say "plan: brew install $*"
            return 0
        fi
        brew install "$@"
        return $?
    fi
    _sudo=''
    if [ "$(id -u)" -ne 0 ]; then
        if have sudo && sudo -n true >/dev/null 2>&1; then
            _sudo='sudo -n'
        else
            say "cannot install $*: no package manager run is available without a password"
            return 1
        fi
    fi
    if have apt-get; then
        if [ "$DRY_RUN" = 1 ]; then
            say "plan: ${_sudo} apt-get install -y $*"
            return 0
        fi
        $_sudo apt-get install -y "$@"
        return $?
    fi
    if have dnf; then
        if [ "$DRY_RUN" = 1 ]; then
            say "plan: ${_sudo} dnf install -y $*"
            return 0
        fi
        $_sudo dnf install -y "$@"
        return $?
    fi
    if have yum; then
        if [ "$DRY_RUN" = 1 ]; then
            say "plan: ${_sudo} yum install -y $*"
            return 0
        fi
        $_sudo yum install -y "$@"
        return $?
    fi
    if have apk; then
        if [ "$DRY_RUN" = 1 ]; then
            say "plan: ${_sudo} apk add $*"
            return 0
        fi
        $_sudo apk add "$@"
        return $?
    fi
    say "cannot install $*: no supported package manager found"
    return 1
}

say "checking tools for the tmux session watcher"
if report; then
    say "all required tools are present"
    exit 0
fi

if [ "$CHECK" = 1 ]; then
    say "check only; nothing was installed"
    exit 1
fi

_failed=0
if ! python_ok; then
    say "installing python3"
    if ! pkg_install python3; then
        _failed=1
    fi
fi
if ! tmux_bin >/dev/null; then
    say "installing tmux"
    if ! pkg_install tmux; then
        _failed=1
    fi
fi

say "checking again"
if report && [ "$_failed" = 0 ]; then
    say "all required tools are present"
    exit 0
fi
say "a required tool is still missing"
exit 1
