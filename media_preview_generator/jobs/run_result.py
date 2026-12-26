"""What one run of the preview pipeline ends with."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class RunResult:
    """What ``run_processing`` hands the job runner.

    Attributes:
        outcome: Per-outcome file counts.
        error: Why the run could not go ahead, or None when it did.
        warning: What the job should warn about even though the run went ahead. With ``error``, the sentence
            for the user.
        webhook_resolution: How a webhook's paths resolved to files; empty for scans.
    """

    outcome: dict[str, int] = field(default_factory=dict)
    error: str | None = None
    warning: str | None = None
    webhook_resolution: dict[str, Any] = field(default_factory=dict)
