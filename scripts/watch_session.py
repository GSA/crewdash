#!/usr/bin/env python3
"""Generic tmux watcher for a Claude session.

Usage:
  watch_session.py <tmux-session> <project-dir> [<write-root> ...]

<tmux-session>  Session whose pane is watched.
<project-dir>   Absolute folder the session is expected to stay inside.
<write-root>    Paths relative to project-dir. Recorded for the log only.
                They do not by themselves allow a write. A write is approved
                only when every file it writes is a scratch file.

Environment:
  WATCH_READ_ROOTS     Colon-separated absolute folders outside the project
                       that may be read, but never written.
  WATCH_WEBHOOK_FILE   Optional file. Line 1 is the URL. Line 2, if present,
                       is the full Authorization header. If unset or missing,
                       alerts are logged and not sent.
  WATCH_LOG_DIR        Where <session>.decisions.log, .state and .heartbeat
                       are written. Default: ~/claude_tank/sessions
  WATCH_POLL_SECONDS   Poll interval. Default: 3
  WATCH_TMUX           tmux binary. Default: ~/.local/bin/tmux
  WATCH_SCRATCH_ROOTS  Colon-separated absolute folders treated as scratch,
                       in addition to the system temporary folders.

What it does, every poll:
  - Approves a permission prompt with Enter (one-time Yes, never "don't ask
    again") when the command is read-only, stays inside the project or a
    read root, and matches no risky or protected pattern.
  - Also approves a write when every path it writes is inside a scratch
    folder: the system temporary folder, /tmp, /private/tmp, or a folder in
    WATCH_SCRATCH_ROOTS. A write that also touches anything else is held.
    Risky commands, protected paths, pushes, installs, and machine-wide
    scans stay held even when they mention scratch.
  - Holds everything else, writes <session>.state as ESCALATE, and sends one
    webhook ping per distinct prompt.
  - When the pane shows neither "esc to interrupt" nor a running timer for
    about 30 seconds, writes IDLE and pings once until the session is active
    again.
  - Resets the remembered prompt when the prompt disappears, so an identical
    prompt later is handled again.
  - If an approved prompt is still showing after about 30 seconds, presses
    Enter once more, then escalates if it is still there.
  - If the session disappears, writes GONE and exits.

It does not edit settings, commit, push, or type into the input box.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

PROMPT_RE = re.compile(
    r"Do you want to (proceed|make this edit|create|overwrite|allow)|❯ 1\. Yes"
)
BUSY_RE = re.compile(r"esc to interrupt|\(\d+s\s*·")

RISKY_RE = re.compile(
    r"""(?ix)
    \bsudo\b
    | \brm\s+(-[a-zA-Z]*r|--recursive)
    | \bgit\s+push\b
    | \bgit\s+add\s+(-A|\.|-u)\b
    | \bgit\s+(reset\s+--hard|clean|checkout\s+--|rebase|commit\s+--amend)\b
    | --no-verify
    | \b(pip3?|npm|npx|brew|uv)\s+(install|add|upgrade)\b
    | \b(curl|wget|ssh|scp|chmod|chown|kill|pkill|docker|launchctl)\b
    | \bdefaults\s+write\b
    | ~/ | \$HOME | \.\./
    | \bfind\s+/
    | \bps\s+aux\b
    """
)

PROTECTED_RE = re.compile(
    r"""(?ix)
    (^|[\s/])CLAUDE\.md\b
    | \.claude/
    | settings(\.local)?\.json
    | (^|[\s/])policy/
    | (^|[\s/])guides/
    | token\.map
    | brad_webhook\.txt
    | git_webhook\.txt
    | \.claude-super
    | \.crewdash
    | (^|[\s/])(MEA|core|private)/
    """
)

WRITE_RE = re.compile(
    r"""(?ix)
    (^|[^0-9])>{1,2}(?!&)
    | \btee\b
    | \bsed\s+-i\b
    | \b(mv|cp|rm|mkdir|touch|chmod|install)\b
    | \bgit\s+(add|commit|stash|tag|mv|rm|restore|apply)\b
    | \.write\(
    | \bjson\.dump\b
    | \bshutil\b
    | \bos\.(remove|rename|replace|unlink)\b
    | --fix\b
    | \b(black|isort)\b(?![^\n]*--check)
    | \bopen\([^)]*['"][wa]
    """
)

READ_ONLY_RE = re.compile(
    r"""(?ix)
    \b(cat|ls|head|tail|wc|rg|grep|pwd|which|date|file|stat|diff|sort|uniq|cut|awk)\b
    | \bsed\s+-n\b
    | --help\b | --version\b
    | \b(black|isort)\s+--check\b
    | \b(flake8|mypy|pylint|bandit|pytest)\b
    | \bgit\s+(status|diff|log|show|rev-parse|ls-files|branch)\b
    | \bpython3?\b
    """
)


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def tmux_bin():
    return os.environ.get("WATCH_TMUX") or str(Path.home() / ".local/bin/tmux")


def tmux(args, check=False):
    return subprocess.run(
        [tmux_bin(), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def session_exists(session):
    return tmux(["has-session", "-t", f"={session}"]).returncode == 0


def capture(session):
    result = tmux(["capture-pane", "-p", "-J", "-t", session])
    if result.returncode != 0:
        return None
    return result.stdout


def prompt_block(pane):
    if not pane or not PROMPT_RE.search(pane):
        return None
    lines = pane.splitlines()
    hit = None
    for i, line in enumerate(lines):
        if PROMPT_RE.search(line):
            hit = i
    if hit is None:
        return None
    start = max(0, hit - 40)
    return "\n".join(lines[start : hit + 6]).strip()


def command_text(block):
    lines = block.splitlines()
    body = []
    started = False
    for line in lines:
        if re.search(r"Bash command|Edit file|Write file|Create file|Read file", line):
            started = True
            body.append(line)
            continue
        if PROMPT_RE.search(line):
            break
        if started:
            cleaned = re.sub(r"^\s*│\s?", "", line)
            body.append(cleaned)
    if not body:
        body = lines
    return "\n".join(body)


def absolute_paths(text):
    found = re.findall(r"(?<![\w.-])(/[^\s'\"`|;,)]+)", text)
    return found


def under(path, root):
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (ValueError, OSError):
        return str(path).startswith(str(root).rstrip("/") + "/") or str(path) == str(root).rstrip("/")



def scratch_roots():
    roots = []
    for candidate in (
        "/tmp",
        "/private/tmp",
        os.environ.get("TMPDIR") or "",
        os.environ.get("TMP") or "",
        os.environ.get("TEMP") or "",
    ):
        if candidate:
            roots.append(candidate)
    extra = os.environ.get("WATCH_SCRATCH_ROOTS", "")
    roots.extend(r for r in extra.split(":") if r)
    seen = []
    for root in roots:
        resolved = str(Path(root).expanduser())
        if resolved not in seen:
            seen.append(resolved)
    return seen


def is_scratch(path, roots=None):
    roots = scratch_roots() if roots is None else roots
    text = str(path)
    if not text.startswith("/"):
        return False
    if ".." in Path(text).parts:
        return False
    return any(under(text, root) for root in roots)


WRITE_TARGET_RE = re.compile(
    r"""(?x)
    (?:^|[^0-9>])>{1,2}\s*([^\s'\"`|;,&]+)
    | \btee\s+(?:-[a-zA-Z]+\s+)*([^\s'\"`|;,&]+)
    | \b(?:touch|mkdir|rm)\s+(?:-[a-zA-Z]+\s+)*([^\s'\"`|;,&]+)
    | \b(?:cp|mv|install)\s+(?:-[a-zA-Z]+\s+)*(?:\S+\s+)+([^\s'\"`|;,&]+)
    | \bsed\s+-i\S*\s+(?:'[^']*'|\"[^\"]*\"|\S+)\s+([^\s'\"`|;,&]+)
    | \bopen\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"][wa]
    """
)


def file_prompt_path(block):
    lines = block.splitlines()
    for i, line in enumerate(lines):
        if re.search(r"(?i)\b(Edit file|Write file|Create file)\b", line):
            rest = re.sub(r"(?i)^.*\b(Edit file|Write file|Create file)\b\s*", "", line).strip()
            rest = re.sub(r"^\s*│\s?", "", rest).strip()
            if rest.startswith("/"):
                return rest.split()[0]
            for later in lines[i + 1 : i + 4]:
                cleaned = re.sub(r"^\s*│\s?", "", later).strip()
                if cleaned.startswith("/"):
                    return cleaned.split()[0]
    return None


def write_targets(block, text):
    targets = []
    prompted = file_prompt_path(block)
    if prompted:
        targets.append(prompted)
    for match in WRITE_TARGET_RE.finditer(text):
        for group in match.groups():
            if group:
                targets.append(group.strip("'\""))
    # tee writes every file argument, not only the first.
    for match in re.finditer(r"\btee\b([^\n;&|]*)", text):
        for word in match.group(1).split():
            if word.startswith("-"):
                continue
            targets.append(word.strip("'\""))
    return targets


def scratch_write_ok(block, text):
    if re.search(r"(?im)\b(Edit file|Write file|Create file)\b", block) or WRITE_RE.search(text):
        targets = write_targets(block, text)
        if not targets:
            return False
        return all(is_scratch(t) for t in targets)
    return False

def classify(block, project, read_roots):
    text = command_text(block)
    if RISKY_RE.search(text):
        match = RISKY_RE.search(text)
        return False, f"risky pattern {match.group(0).strip()}"
    if PROTECTED_RE.search(text):
        match = PROTECTED_RE.search(text)
        return False, f"protected path {match.group(0).strip()}"
    scratch_ok = scratch_write_ok(block, text)
    allowed = [project, *read_roots, "/dev/null", *scratch_roots()]
    for path in absolute_paths(text):
        if path.startswith("/dev/"):
            continue
        if not any(under(path, root) for root in allowed):
            return False, f"path outside project: {path}"
    is_file_write = bool(
        re.search(r"(?im)^\s*(Edit file|Write file|Create file)\b", block)
        or re.search(r"(?im)\b(Edit file|Write file|Create file)\b", block)
    )
    if is_file_write or WRITE_RE.search(text):
        if scratch_ok:
            return True, "writes only to scratch"
        if is_file_write:
            return False, "file edit or write (routed for review)"
        return False, "possible write (routed for review)"
    if READ_ONLY_RE.search(text):
        return True, "read-only"
    return False, "not recognized as read-only"


class Watcher:
    def __init__(self, session, project, write_roots):
        self.session = session
        self.project = str(Path(project).expanduser().resolve())
        self.write_roots = write_roots
        roots = os.environ.get("WATCH_READ_ROOTS", "")
        self.read_roots = [r for r in roots.split(":") if r]
        self.log_dir = Path(os.environ.get("WATCH_LOG_DIR") or (Path.home() / "claude_tank/sessions"))
        self.poll = float(os.environ.get("WATCH_POLL_SECONDS") or 3)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.last_hash = None
        self.escalated = None
        self.same_approved_ticks = 0
        self.retried_hash = None
        self.idle_ticks = 0
        self.idle_pinged = False

    def path(self, suffix):
        return self.log_dir / f"{self.session}.{suffix}"

    def log(self, message, block=None):
        with self.path("decisions.log").open("a") as fh:
            fh.write(f"[{now()}] {message}\n")
            if block:
                fh.write(block.rstrip() + "\n\n")

    def state(self, status, detail=""):
        self.path("state").write_text(f"{status} {now()}\n{detail}".rstrip() + "\n")

    def heartbeat(self):
        self.path("heartbeat").write_text(now() + "\n")

    def ping(self, kind, reason):
        webhook = os.environ.get("WATCH_WEBHOOK_FILE")
        if not webhook:
            self.log(f"PING skipped ({kind}): no WATCH_WEBHOOK_FILE")
            return
        path = Path(webhook).expanduser()
        if not path.is_file():
            self.log(f"ping failed: webhook file missing")
            return
        lines = path.read_text().splitlines()
        if not lines or not lines[0].strip():
            self.log("ping failed: webhook file empty")
            return
        url = lines[0].strip()
        headers = {"Content-Type": "application/json"}
        if len(lines) > 1 and lines[1].strip():
            header = lines[1].strip()
            if ":" in header:
                name, value = header.split(":", 1)
                headers[name.strip()] = value.strip()
        payload = json.dumps(
            {"session": self.session, "kind": kind, "reason": reason[:300]}
        ).encode()
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp.read()
            self.log(f"PINGED ({kind})")
        except Exception as exc:
            self.log(f"ping failed: {type(exc).__name__}")

    def approve_once(self, block):
        again = prompt_block(capture(self.session) or "")
        if not again or again != block:
            self.log("ABORTED approve: prompt changed or gone")
            return False
        tmux(["send-keys", "-t", self.session, "Enter"])
        return True

    def handle_prompt(self, block):
        digest = hashlib.sha1(block.encode()).hexdigest()
        ok, reason = classify(block, self.project, self.read_roots)
        if ok:
            if digest != self.last_hash:
                if self.approve_once(block):
                    self.log(f"APPROVED ({reason})", block)
                    self.state("OK", reason)
                self.last_hash = digest
                self.same_approved_ticks = 0
                self.retried_hash = None
                return
            self.same_approved_ticks += 1
            if self.same_approved_ticks >= 10 and self.retried_hash != digest:
                if self.approve_once(block):
                    self.log(f"RETRIED APPROVE ({reason}; stuck 30s)", block)
                self.retried_hash = digest
                self.same_approved_ticks = 0
                return
            if self.same_approved_ticks >= 10 and self.retried_hash == digest:
                if self.escalated != digest:
                    self.log("ESCALATED (approved prompt did not clear)", block)
                    self.state("ESCALATE", "approved prompt did not clear\n" + block)
                    self.ping("escalate", "approved prompt did not clear")
                    self.escalated = digest
            return
        if self.escalated != digest:
            self.log(f"ESCALATED ({reason})", block)
            self.state("ESCALATE", f"{reason}\n{block}")
            self.ping("escalate", reason)
            self.escalated = digest

    def handle_idle(self, pane):
        if BUSY_RE.search(pane or ""):
            self.idle_ticks = 0
            self.idle_pinged = False
            if self.path("state").exists() and self.path("state").read_text().startswith("IDLE"):
                self.state("OK")
            return
        self.idle_ticks += 1
        if self.idle_ticks >= 10 and not self.idle_pinged:
            tail = "\n".join((pane or "").splitlines()[-80:])[-6000:]
            self.log("IDLE: waiting for input")
            self.state("IDLE", tail)
            self.ping("idle", "waiting for input")
            self.idle_pinged = True

    def loop(self):
        self.log(f"WATCH START project={self.project} write_roots={','.join(self.write_roots) or '-'}")
        while True:
            self.heartbeat()
            if not session_exists(self.session):
                self.log("session gone")
                self.state("GONE")
                return
            pane = capture(self.session)
            if pane is None:
                self.log("session gone")
                self.state("GONE")
                return
            block = prompt_block(pane)
            if block:
                self.idle_ticks = 0
                self.idle_pinged = False
                self.handle_prompt(block)
            else:
                self.last_hash = None
                self.same_approved_ticks = 0
                self.retried_hash = None
                self.escalated = None
                self.handle_idle(pane)
            time.sleep(self.poll)


def main(argv):
    if len(argv) < 3 or argv[1] in ("-h", "--help"):
        print(__doc__.strip())
        return 0 if len(argv) >= 2 and argv[1] in ("-h", "--help") else 2
    session = argv[1]
    project = argv[2]
    write_roots = argv[3:]
    if not Path(project).expanduser().is_dir():
        print(f"project dir not found: {project}", file=sys.stderr)
        return 2
    Watcher(session, project, write_roots).loop()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
