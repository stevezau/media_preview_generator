"""How far a file that joins a waiting job pushes back its start: the preview webhook batch, and the Intro & Credits,
loudness and voice activity jobs a webhook queues beside it."""

from __future__ import annotations

# The longest a job waits from its creation while joining files keep pushing its start back, so a sender that never
# stops can't hold the files that arrived first. A single delay longer than this is still honoured in full.
MAX_JOIN_WAIT_S = 600


def max_join_wait_s(delay_s: float, earlier_s: float = 0.0) -> float:
    """The longest a job may wait from its creation.

    Args:
        delay_s: The delay of the file joining now.
        earlier_s: The longest wait the job was already allowed.

    Returns:
        Seconds.
    """
    return max(MAX_JOIN_WAIT_S, delay_s, earlier_s)


def joined_start_in_s(delay_s: float, *, waited_s: float, max_wait_s: float) -> float:
    """How long from now a job starts once a file has joined it: the file's delay, within the job's longest wait.

    Args:
        delay_s: The joining file's delay.
        waited_s: How long ago the job was created.
        max_wait_s: :func:`max_join_wait_s`.

    Returns:
        Seconds, never negative.
    """
    return min(delay_s, max(0.0, max_wait_s - waited_s))
