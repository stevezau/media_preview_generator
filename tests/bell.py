"""Isolating the notification bell in tests: cards from sources a test isn't about come from the machine it runs on."""

from __future__ import annotations

from media_preview_generator.web import notifications as notif


def silence_bell_sources(monkeypatch, *keep: str) -> None:
    """Make every card builder return nothing except those named in ``keep``.

    Builders are found by name (``_build_*_notification`` returns one card or None, ``_build_*_notifications`` a
    list), so a new source needs no test edits.
    """
    builders = [name for name in vars(notif) if name.startswith("_build_")]
    assert set(keep) <= set(builders), f"no such card builder: {sorted(set(keep) - set(builders))}"
    for name in builders:
        if name not in keep:
            nothing = (lambda: []) if name.endswith("_notifications") else (lambda: None)
            monkeypatch.setattr(notif, name, nothing)
