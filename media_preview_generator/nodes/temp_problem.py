"""Why a node can't use its temp folder: the sentence the node says, and the cause the app picks its advice by."""

from __future__ import annotations

from typing import NamedTuple

# The causes, sent as ``temp.problem_kind`` in ``/v1/info``.
TEMP_FULL = "full"
TEMP_READ_ONLY = "read_only"
TEMP_PERMISSION = "permission"
TEMP_MISSING = "missing"
TEMP_OTHER = "other"


class TempProblem(NamedTuple):
    """One problem with the temp folder.

    Attributes:
        message: A sentence naming the folder and what happened.
        kind: One of the ``TEMP_*`` causes.
    """

    message: str
    kind: str
