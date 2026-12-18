#!/usr/bin/env python3
"""Checks for watch_session.classify. Run: python3 scripts/test_watch_session.py"""

import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("watch_session", HERE / "watch_session.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

PROJECT = "/Users/tamnguyen/Documents/GitHub/example"


def bash(command):
    return (
        "Bash command\n"
        f"│ {command}\n"
        "Do you want to proceed?\n"
        "❯ 1. Yes\n"
        "  2. No"
    )


CASES = [
    ("read-only git status", bash("git status -sb"), True),
    ("scratch redirect", bash("echo hi > /tmp/scratch/note.txt"), True),
    (
        "scratch file write",
        "Write file\n/tmp/claude-501/scratchpad/out.md\n"
        "Do you want to create out.md?\n❯ 1. Yes\n  2. No",
        True,
    ),
    ("copy into scratch", bash("cp stage1/rec/a.txt /tmp/scratch/a.txt"), True),
    ("project write", bash("echo hi > stage1/rec/out.txt"), False),
    ("write outside scratch", bash("echo hi > /Users/tamnguyen/Documents/secret.txt"), False),
    ("copy out of scratch into project", bash("cp /tmp/a.txt stage1/rec/a.txt"), False),
    ("tee also writes project", bash("tee /tmp/scratch/a stage1/out.txt"), False),
    ("machine-wide find", bash("find / -name x"), False),
    ("git push", bash("git push"), False),
    ("protected settings", bash("cat .claude/settings.local.json"), False),
    ("recursive delete in scratch", bash("rm -rf /tmp/scratch"), False),
    (
        "protected file under tmp",
        "Write file\n/tmp/.claude/settings.json\n"
        "Do you want to create settings.json?\n❯ 1. Yes\n  2. No",
        False,
    ),
    ("parent traversal out of tmp", bash("echo hi > /tmp/../Users/tamnguyen/x"), False),
]


def main():
    failed = 0
    for name, block, expect in CASES:
        ok, reason = watch.classify(block, PROJECT, [])
        if ok != expect:
            failed += 1
            print(f"FAIL {name}: approved={ok} expected={expect} ({reason})")
        else:
            print(f"ok   {name}: {reason}")
    if failed:
        print(f"{failed} failed")
        return 1
    print(f"{len(CASES)} passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
