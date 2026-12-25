"""Which server a new library job is for, and which libraries it scans: the same answer for a job started by hand and
one a schedule starts."""

from typing import Any

from .settings_manager import saved_server_labels

ServerColumns = tuple[str | None, str | None, str | None]
_NO_SERVER: ServerColumns = (None, None, None)


def infer_server_from_library_id(library_id: str) -> ServerColumns:
    """Find the configured media server that owns ``library_id``.

    Returns (server_id, server_name, server_type) or (None, None, None)
    when the id matches no configured library OR when two or more
    enabled servers share the same library id (Plex assigns library
    ids sequentially per-server starting at "1", so multi-Plex installs
    almost always have id collisions, and picking the first match would
    scan the wrong server).

    Used to attribute a job to its server when the caller sends only
    library ids, so it must refuse rather than guess when it can't
    disambiguate.

    Disabled servers don't compete for the id — they're off-air and
    can't satisfy a job either way.
    """
    from .settings_manager import get_settings_manager  # looked up per call: tests stand in for it there

    if not library_id:
        return _NO_SERVER
    needle = str(library_id)
    raw = get_settings_manager().get("media_servers")
    if not isinstance(raw, list):
        return _NO_SERVER
    matches: list[dict] = []
    for entry in raw:
        if not isinstance(entry, dict) or not entry.get("enabled", True):
            continue
        for lib in entry.get("libraries") or []:
            if isinstance(lib, dict) and str(lib.get("id") or "") == needle:
                matches.append(entry)
                break  # one library match per server is enough
    if len(matches) != 1:
        # Zero matches → unknown id. Multiple → ambiguous (multi-Plex
        # id collision); refuse to guess so the caller / UI is forced
        # to pass server_id explicitly.
        return _NO_SERVER
    entry = matches[0]
    return (
        entry.get("id"),
        entry.get("name") or entry.get("id"),
        (entry.get("type") or "").lower() or None,
    )


def infer_server_from_library_ids(library_ids: list[str]) -> ServerColumns:
    """Infer a single-server scope from a list of selected library ids.

    If every ``library_id`` in the list maps to the same configured
    server, return that server's attribution tuple so the caller can
    pin the dispatch. Returns ``(None, None, None)`` when the list is
    empty, when any id is unknown, or when the ids span multiple
    servers (mixed selection → unpinned peer-equal dispatch is the
    correct fall-back behaviour).

    Without this, picking several libraries of one Plex server would leave ``server_id`` unset, and the
    multi-server dispatcher would publish every file to Emby and Jellyfin too.
    """
    if not library_ids:
        return _NO_SERVER
    first = infer_server_from_library_id(library_ids[0])
    if not first[0]:
        return _NO_SERVER
    for library_id in library_ids[1:]:
        if infer_server_from_library_id(library_id)[0] != first[0]:
            return _NO_SERVER
    return first


def resolve_job_server(server_id: str | None, library_ids: list[str]) -> ServerColumns:
    """The server columns for a new job: the server it names, else the one server that has all its libraries.

    A named server that isn't configured any more keeps its id: the job then says no enabled server matches, where an
    unpinned one would scan every server.

    Args:
        server_id: The server the job was asked for, if any.
        library_ids: The library ids it was asked for, if any.
    """
    if not server_id:
        return infer_server_from_library_ids(library_ids)
    labels = saved_server_labels(server_id)
    return server_id, labels.get("server_name"), labels.get("server_type")


def set_library_scope(
    config: dict[str, Any],
    *,
    picks: list[dict[str, str]] | None = None,
    library_ids: list[str] | None = None,
    library_names: list[str] | None = None,
) -> None:
    """Leave a library job's config with exactly one library selection.

    The most exact one given wins. With none given, the most exact one the config already holds stays, and a config
    with none scans every library.

    Args:
        config: The new job's config, changed in place.
        picks: ``{server_id, library_id}`` pairs.
        library_ids: Library ids of one server.
        library_names: Library names (or ids), as ``selected_libraries`` takes them.
    """
    given = {"libraries": picks, "selected_library_ids": library_ids, "selected_libraries": library_names}
    chosen = next(((key, value) for key, value in given.items() if value), None)
    if chosen is None:
        chosen = next(((key, config[key]) for key in given if config.get(key)), ("selected_libraries", []))
    for key in given:
        config.pop(key, None)
    config[chosen[0]] = chosen[1]
