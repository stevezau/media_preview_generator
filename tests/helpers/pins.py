"""The versions a requirements file or lock pins."""

import re
from pathlib import Path

from packaging.utils import canonicalize_name

_PIN = re.compile(r"^([A-Za-z0-9._-]+)==([^\s;\\]+)", re.M)


def pins(path: Path) -> dict[str, str]:
    """``{name: version}`` of each ``name==version`` line, whatever marker or hashes follow it."""
    return {canonicalize_name(name): version for name, version in _PIN.findall(path.read_text(encoding="utf-8"))}
