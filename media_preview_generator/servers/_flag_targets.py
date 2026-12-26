"""Which ``(flag, value)`` pairs a Setup Health change may write, for every server type."""

from __future__ import annotations

from collections.abc import Container


def flag_refusal(flag: str, value: object, offered: Container[str]) -> str | None:
    """Why ``flag`` can't be set to ``value``.

    Only a real boolean is written: the typed confirmation is asked for ``False`` itself, so a "false" or 0 turned
    into False here would skip it.

    Args:
        flag: The setting's name.
        value: The value asked for.
        offered: The settings this server type offers.

    Returns:
        An ``apply_flag_values`` result string, or None when the change may be made.
    """
    if flag not in offered:
        return "error: this app doesn't change that setting"
    if not isinstance(value, bool):
        return "error: the value must be true or false"
    return None
