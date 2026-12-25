"""The Dockerfile split by build stage, for the tests of what each stage does."""

from __future__ import annotations

import re
from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"


def stages() -> dict[str, str]:
    """Each build stage's instructions (comments left out) by stage name (``""`` for the unnamed final stage)."""
    by_name = {}
    for block in re.split(r"(?m)^FROM ", DOCKERFILE.read_text())[1:]:
        header, _, body = block.partition("\n")
        instructions = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("#"))
        by_name[header.split(" AS ", 1)[1].strip() if " AS " in header else ""] = instructions
    return by_name
