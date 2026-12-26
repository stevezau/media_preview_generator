"""When a file counts as cut short, in one place for the preview, Intro & Credits and the Plex publisher."""

# A video that stops at least this long before its stated length is a file cut short; less is the container's own slack.
CUT_SHORT_MIN_S = 30.0


def is_cut_short(readable_s: float | None, stated_s: float | None) -> bool:
    """Whether a file's video stops ``CUT_SHORT_MIN_S`` or more before the length it states.

    Args:
        readable_s: Seconds into the file its video can be read, or None when that isn't known.
        stated_s: The length the file states, in seconds, or None when unknown.

    Returns:
        False when either is unknown.
    """
    if readable_s is None or not stated_s or stated_s <= 0:
        return False
    return readable_s <= stated_s - CUT_SHORT_MIN_S
