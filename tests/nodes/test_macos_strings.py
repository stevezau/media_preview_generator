"""The words the macOS installers print say "login item" and name what failed, not launchd agents or micromamba."""

from __future__ import annotations

import re

from tests.nodes.macos_sh import MACOS

# lock-worker-env.sh is for developers; the others print to the person installing.
SCRIPTS = ("_common.sh", "install.sh", "install-worker.sh", "uninstall-worker.sh")


def test_installer_messages_avoid_internal_names():
    printed = re.compile(r'^\s*(?:.*\|\| )?(?:fail|echo) "')
    offenders = [
        f"{name}: {line.strip()}"
        for name in SCRIPTS
        for line in (MACOS / name).read_text(encoding="utf-8").splitlines()
        if printed.match(line) and re.search(r"launchd agent|micromamba", line, re.I)
    ]
    assert offenders == []
