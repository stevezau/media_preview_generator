"""Scrubbers the VCR cassette hooks use (see ``vcr_config`` in tests/conftest.py)."""

from __future__ import annotations

import os
import re

# vcrpy calls ``before_record_request(request)`` and ``before_record_response(response)``
# as two separate hooks — ``Cassette.append`` invokes them back-to-back for the same
# interaction, but ``before_record_response`` only ever receives the response, never the
# request it answers. ``_scrub_response_body`` needs the request PATH to scope certain
# carve-outs (e.g. only treat an ``Items`` array as MediaSegments-shaped when it actually
# came from a ``/MediaSegments`` request, not any Emby/Jellyfin endpoint that happens to
# return sparse dicts). Recording is synchronous and single-interaction-at-a-time within a
# process, so stashing the path here and reading it in ``_scrub_response_body`` right after
# is safe — by the time the next request is scrubbed, this response has already been handled.
_last_recorded_request_path = ""
_last_recorded_request_query = ""


def _scrub_request_uri(request):
    """Replace the recorded URI's host/port/scheme with a fake one.

    Cassettes commit to the repo, so the URI MUST NOT leak:
    - LAN IPs (``192.168.1.20``)
    - Plex direct cert hostnames (``192-168-1-20.<32 hex digits>.plex.direct``)
      — these encode the user's Plex ``machineIdentifier``.
    - Custom port numbers that hint at network topology.
    - The recording user's Emby/Jellyfin id (``/Users/<id>/Items/...`` and ``UserId=<id>``):
      the value of every environment variable whose name ends in ``_USER_ID`` becomes
      ``FAKE_USER_ID``, so a test replays them with ``user_id="FAKE_USER_ID"``. vcrpy
      also runs this hook on replay, where those variables aren't set: a test sending
      any other id doesn't match.

    Replaces every recorded request URI with a generic ``http://fake-server``
    prefix, keeping the path + query (which IS the API contract we
    want to pin) intact. vcrpy's ``match_on`` is configured to match
    on path + query only, so the scrubbed URI still replays correctly.
    """
    from urllib.parse import urlparse, urlunparse

    global _last_recorded_request_path, _last_recorded_request_query
    parsed = urlparse(request.uri)
    _last_recorded_request_path = parsed.path
    _last_recorded_request_query = parsed.query
    path, query = parsed.path, parsed.query
    for variable, user_id in os.environ.items():
        if variable.endswith("_USER_ID") and user_id:
            path = re.sub(rf"/Users/{re.escape(user_id)}(?=/|$)", "/Users/FAKE_USER_ID", path)
            query = re.sub(rf"\bUserId={re.escape(user_id)}(?=&|$)", "UserId=FAKE_USER_ID", query)
    fake = parsed._replace(scheme="http", netloc="fake-server", path=path, query=query)
    request.uri = urlunparse(fake)
    return request


def _scrub_response_body(response):
    """Scrub identifying data out of vendor API response bodies.

    Cassettes commit to the repo, so the response body MUST NOT leak:
    - Plex ``machineIdentifier`` (server fingerprint)
    - Plex ``friendlyName`` (server name)
    - Plex ``myPlexUsername`` (the recording account's real plex.tv email)
    - Plex ``countryCode`` (where the server is) and ``librarySectionUUID``
    - Emby/Jellyfin ``ServerId`` / ``ServerName``, and ``/System/Info``'s own ``Id``
    - Library titles / item titles / file paths from the user's actual
      library

    Replaces all of the above with FAKE_* placeholders. The scrub is
    aggressive — it preserves request/response SHAPE but not the
    user's data — exactly what the cassette is for (contract pinning,
    not data fixture).

    Called by vcrpy's ``before_record_response`` hook at record time.
    Replay reads the already-scrubbed body from disk, so this never
    runs in CI.
    """
    # Response-header scrub. vcrpy's ``filter_headers`` config applies
    # to REQUEST headers only; we do response headers ourselves.
    # ``Private-Network-Access-Id`` is the Emby ServerId, and
    # ``Private-Network-Access-Name`` is the container hostname.
    fake_headers = {
        "private-network-access-id": "FAKE_PNA_ID",
        "private-network-access-name": "FAKE_PNA_NAME",
        "set-cookie": "FAKE_SET_COOKIE",
    }
    headers = response.get("headers") or {}
    for name in headers:
        if name.lower() in fake_headers:
            headers[name] = [fake_headers[name.lower()]]

    body = response.get("body", {})
    raw = body.get("string")
    if not raw:
        return response
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8", errors="replace")
        except Exception:
            return response
    else:
        text = str(raw)

    # JSON: Plex `/library/sections` returns
    # ``{"MediaContainer": {"machineIdentifier": "...", "friendlyName": "...", "Directory": [...]}}``;
    # Emby/Jellyfin return ``{"Items": [{"Path": "...", "Name": "..."}]}``.
    substitutions = [
        # Plex
        (r'"machineIdentifier"\s*:\s*"[^"]+"', '"machineIdentifier":"FAKE_PLEX_MID"'),
        (r'"friendlyName"\s*:\s*"[^"]+"', '"friendlyName":"FAKE_PLEX_NAME"'),
        (r'machineIdentifier="[^"]+"', 'machineIdentifier="FAKE_PLEX_MID"'),
        (r'friendlyName="[^"]+"', 'friendlyName="FAKE_PLEX_NAME"'),
        # Plex's ``GET /`` root identity response (every ``plex.query``/``_connect()``
        # call triggers this) carries the recording account's plex.tv email in
        # ``myPlexUsername`` — real PII, not a server fingerprint. XML and JSON forms.
        (r'"myPlexUsername"\s*:\s*"[^"]*"', '"myPlexUsername":"plex-user@example.invalid"'),
        (r'myPlexUsername="[^"]*"', 'myPlexUsername="plex-user@example.invalid"'),
        (r'"countryCode"\s*:\s*"[^"]*"', '"countryCode":"FAKE_COUNTRY"'),
        (r'countryCode="[^"]*"', 'countryCode="FAKE_COUNTRY"'),
        (r'"librarySectionUUID"\s*:\s*"[^"]*"', '"librarySectionUUID":"FAKE_LIBRARY_UUID"'),
        (r'librarySectionUUID="[^"]*"', 'librarySectionUUID="FAKE_LIBRARY_UUID"'),
        # Emby / Jellyfin
        (r'"ServerId"\s*:\s*"[^"]+"', '"ServerId":"FAKE_SERVER_ID"'),
        (r'"ServerName"\s*:\s*"[^"]+"', '"ServerName":"FAKE_SERVER_NAME"'),
        # Emby/Jellyfin's ``/System/Info`` response embeds real network
        # topology: the host's WAN IP (``WanAddress``/``RemoteAddresses``),
        # LAN IP (``LocalAddress``/``LocalAddresses``), and — via
        # ``WakeOnLanInfo`` — the NIC's real MAC address. All of these
        # identify the real recording server, same trust level as
        # ``machineIdentifier``/``friendlyName`` above.
        (r'"WanAddress"\s*:\s*"[^"]*"', '"WanAddress":"http://FAKE_WAN_IP:0"'),
        (r'"RemoteAddresses"\s*:\s*\[[^\]]*\]', '"RemoteAddresses":["http://FAKE_WAN_IP:0"]'),
        (r'"LocalAddress"\s*:\s*"[^"]*"', '"LocalAddress":"http://FAKE_LAN_IP:0"'),
        (r'"LocalAddresses"\s*:\s*\[[^\]]*\]', '"LocalAddresses":["http://FAKE_LAN_IP:0"]'),
        (r'"MacAddress"\s*:\s*"[^"]*"', '"MacAddress":"FAKE_MAC_ADDRESS"'),
    ]
    scrubbed = text
    for pattern, replacement in substitutions:
        scrubbed = re.sub(pattern, replacement, scrubbed)

    # JSON Items / Directory array handling — two paths:
    #
    # 1. **Synthetic test-stack data** (every item's Path starts with
    #    ``/em-media/``, ``/jf-media/``, or ``/media/Movies/Test ``).
    #    These are the deterministic fixtures generated by
    #    ``tests/integration/generate_test_media.sh``; they're safe to
    #    commit verbatim. We strip per-item identifying fields
    #    (``ServerId``, ``Etag``) but keep ``Id`` / ``Name`` / ``Path``
    #    intact so HIT cassettes can actually return items the SUT
    #    will match against.
    #
    # 2. **Anything else** (defensive fallback for "developer
    #    accidentally pointed PLEX_URL at their live server"). Collapse
    #    the array entirely — we can't know if the items leak PII
    #    without inspecting every field. Loses HIT recall, but losing
    #    a cassette is much cheaper than leaking a library listing.
    #
    # The recording workflow (``tests/integration/up.sh``) ensures
    # path 1 is the normal case; path 2 is the safety net.
    #
    # ``/media/synth-chapters/`` is the Intro & Credits cassettes' synthetic show —
    # generated fixtures, same trust level as the other prefixes.
    _SYNTHETIC_PREFIXES = ("/em-media/", "/jf-media/", "/media/Movies/Test ", "/media/synth-chapters/")

    # Jellyfin's core ``/MediaSegments`` items (``ItemId``/``Type``/``StartTicks``/
    # ``EndTicks``, optionally ``Id``) carry no path, title, or other
    # user-identifying field at all — the schema itself has nothing to
    # leak, so these are safe to keep regardless of ``Path``. Without this,
    # every MediaSegments response fails the ``Path``-prefix check above
    # (it has no ``Path`` key) and gets collapsed to ``[]``, destroying the
    # marker cassettes' test data even though nothing PII-bearing was ever
    # in the body.
    #
    # Scoped two ways so this can't widen to cover a real, unrelated Items
    # response: (1) gated on the request actually being ``/MediaSegments``
    # (via ``_last_recorded_request_path`` — vcrpy hands this hook the
    # response only, never the request, see the comment above
    # ``_scrub_request_uri``), and (2) the item must carry every required
    # key, not merely a subset — a sparse real item like ``{"Id":
    # ..., "Type": ...}`` from some other endpoint has the right key
    # NAMES but is missing ``ItemId``/``StartTicks``/``EndTicks`` and so
    # fails this check and falls through to the defensive collapse.
    _REQUIRED_MEDIA_SEGMENT_KEYS = {"ItemId", "Type", "StartTicks", "EndTicks"}
    _ALLOWED_MEDIA_SEGMENT_KEYS = _REQUIRED_MEDIA_SEGMENT_KEYS | {"Id"}

    def _all_media_segments(items):
        if not _last_recorded_request_path.startswith("/MediaSegments"):
            return False
        return all(
            isinstance(it, dict) and _REQUIRED_MEDIA_SEGMENT_KEYS <= it.keys() <= _ALLOWED_MEDIA_SEGMENT_KEYS
            for it in items
        )

    # An ``/Items?Ids=<id>`` lookup (``item_missing`` with an API key) only pins whether the server lists the id.
    # Jellyfin answers it without ``Path``/``MediaSources``, so the synthetic check above can't vouch for the item;
    # rather than collapse the list (which turns "the server has it" into "it's gone" on replay), each item is cut to
    # its opaque ``Id`` and ``Type``, which identify nothing. Scoped to exactly that request: path ``/Items`` and a
    # query of ``Ids`` alone.
    def _id_lookup_items(items):
        from urllib.parse import parse_qs

        if _last_recorded_request_path != "/Items" or set(parse_qs(_last_recorded_request_query)) != {"Ids"}:
            return None
        if not all(isinstance(it, dict) and "Id" in it for it in items):
            return None
        return [{key: it[key] for key in ("Id", "Type") if key in it} for it in items]

    def _synthetic_item(item):
        if not isinstance(item, dict):
            return False
        if item.get("Path"):
            return str(item["Path"]).startswith(_SYNTHETIC_PREFIXES)
        # An Emby item asked for other fields (``Chapters,MediaSources``) comes without its ``Path``: it is known by
        # the files of its versions instead.
        sources = item.get("MediaSources")
        return bool(sources) and all(
            isinstance(src, dict) and str(src.get("Path") or "").startswith(_SYNTHETIC_PREFIXES) for src in sources
        )

    def _all_synthetic(items):
        return all(_synthetic_item(it) for it in items) or _all_media_segments(items)

    def _strip_item_identifiers(items):
        for it in items:
            if not isinstance(it, dict):
                continue
            if "ServerId" in it:
                it["ServerId"] = "FAKE_SERVER_ID"
            if "Etag" in it:
                it["Etag"] = "FAKE_ETAG"

    try:
        import json

        parsed = json.loads(scrubbed)
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, dict):
        # Emby's and Jellyfin's server id. Only the top-level one: Jellyfin nests public Chromecast app ids below it.
        if "/System/Info" in _last_recorded_request_path and "Id" in parsed:
            parsed["Id"] = "FAKE_SERVER_ID"
            scrubbed = json.dumps(parsed)
        # Emby/Jellyfin envelope.
        items = parsed.get("Items")
        if isinstance(items, list) and items:
            if _all_synthetic(items):
                _strip_item_identifiers(items)
            elif (id_only := _id_lookup_items(items)) is not None:
                parsed["Items"] = id_only
            else:
                parsed["Items"] = []
                parsed["TotalRecordCount"] = 0
            scrubbed = json.dumps(parsed)
        # Plex JSON envelope: ``{"MediaContainer": {"size": N, "Metadata": [...]}}``.
        mc = parsed.get("MediaContainer") if isinstance(parsed, dict) else None
        if isinstance(mc, dict):
            metadata = mc.get("Metadata")
            if isinstance(metadata, list) and metadata:
                if _all_synthetic(metadata):
                    _strip_item_identifiers(metadata)
                else:
                    mc["Metadata"] = []
                    mc["size"] = 0
                scrubbed = json.dumps(parsed)
            # Directory array (e.g. /library/sections lists library
            # names + their on-disk locations — strong PII even on
            # the test stack since location strings are ``/media``,
            # which is fine, but tightening up to be explicit).
            directory = mc.get("Directory")
            if isinstance(directory, list) and directory:
                # Always collapse Directory — never has Path-based
                # content that can be identified as synthetic.
                mc["Directory"] = []
                mc["size"] = 0
                scrubbed = json.dumps(parsed)

    # Plex XML responses (plexapi's session uses XML by default for
    # ``plex.query`` / ``plex.fetchItems`` — different from raw
    # requests with Accept: application/json). Scrub user-identifying
    # attributes:
    # - <Directory ...> entries inside <MediaContainer> list each
    #   library by title + uuid + locations. Strip everything except
    #   the structural envelope.
    # - <Location path="/mnt/media/Movies" /> embeds the user's actual
    #   mount paths.
    # - <Video>/<Episode>/<Movie> Metadata children embed every
    #   identifying field (title, summary, file path, IMDB tag).
    #
    # **Synthetic-data carve-out**: when the response references the
    # test-stack's synthetic media (paths starting with
    # ``/em-media/``, ``/jf-media/``, or ``/media/Movies/Test ``), we
    # KEEP the structural attributes that HIT cassettes need
    # (``ratingKey``, ``key``, the ``<Media>``/``<Part>`` children
    # carrying the bundle hash + file path). Otherwise we strip the
    # whole element to the structural envelope. Same defensive shape
    # as the JSON ``_all_synthetic`` carve-out for ``Items`` arrays.
    # Detect synthetic test-stack data by Location/file/path attributes.
    # The integration containers mount media at:
    #   Plex: /media/Movies, /media/TV
    #   Emby: /em-media/Movies, /em-media/TV
    #   Jellyfin: /jf-media/Movies, /jf-media/TV
    # The /library/sections response has only ``<Location path="/media/Movies"/>``
    # (no file= attribute), while item-detail responses have ``<Part file="…">``.
    # Match either to keep the synthetic carve-out applied across all
    # request types in the cassette.
    xml_synthetic = bool(
        re.search(
            r'(?:file|path)="(?:/em-media/|/jf-media/|/media/Movies(?:/|")|/media/TV(?:/|")'
            r'|/media/synth-chapters(?:/|")) ?',
            scrubbed,
        )
    )

    # NOTE: synthetic detection MUST run before any of the scrubs
    # below, because the always-on ``<Location path>`` scrub destroys
    # the very attribute the detector inspects.

    # Always-on scrubs (PII regardless of synthetic context):
    always_on = [
        (r'machineIdentifier="[^"]*"', 'machineIdentifier="FAKE_PLEX_MID"'),
        (r'friendlyName="[^"]*"', 'friendlyName="FAKE_PLEX_NAME"'),
        (r'myPlexUsername="[^"]*"', 'myPlexUsername="plex-user@example.invalid"'),
    ]
    for pattern, replacement in always_on:
        scrubbed = re.sub(pattern, replacement, scrubbed, flags=re.DOTALL)
    # ``<Location>`` scrub: defensive collapse on non-synthetic
    # responses; on synthetic responses keep the structural attribute
    # since paths like ``/media/Movies`` aren't PII.
    if not xml_synthetic:
        scrubbed = re.sub(r"<Location\b[^/]*path=\"[^\"]*\"[^/]*/>", '<Location path="/FAKE" />', scrubbed)

    # Directory scrubbing: structural attrs (``key``, ``type``,
    # ``size``) are needed for plexapi to enumerate sections — so HIT
    # cassettes can call ``plex.library.sections()``. PII attrs
    # (``title``, ``uuid``, ``agent``, ``scanner``, ``language``) get
    # surgical scrubs. Inner ``<Location>`` elements are scrubbed by
    # the always_on rule above.
    #
    # On non-synthetic responses (defensive fallback when someone
    # records against a live server), strip Directory wholesale —
    # title + uuid + scanner combinations can fingerprint a server.
    if xml_synthetic:
        # Only strip ``uuid`` (server-fingerprint) — keep ``title``,
        # ``agent``, ``scanner``, ``language`` because plexapi's
        # MovieSection parser dereferences those (``.lower()`` on
        # ``agent``/``scanner``) and a missing attr blows up
        # ``plex.library.sections()`` with NoneType errors. The
        # test-stack library titles are generic ("Movies", "TV Shows")
        # so they aren't PII; agent/scanner are vendor metadata
        # category strings.
        scrubbed = re.sub(r'(<Directory\b[^>]*?)\s+uuid="[^"]*"', r"\1", scrubbed, flags=re.DOTALL)
    else:
        defensive_dir = [
            (r"<Directory\b[^>]*>.*?</Directory>", '<Directory title="FAKE" />'),
            (r"<Directory\b[^/]*/>", '<Directory title="FAKE" />'),
        ]
        for pattern, replacement in defensive_dir:
            scrubbed = re.sub(pattern, replacement, scrubbed, flags=re.DOTALL)

    if not xml_synthetic:
        # Defensive fallback: response references real (non-test-stack)
        # paths. Strip <Video>/<Episode>/<Movie> child elements
        # wholesale — keep the structural envelope, drop everything
        # else (titles, summaries, file paths, IMDB tags, etc.).
        defensive = [
            (r"<Video\b[^>]*>.*?</Video>", '<Video title="FAKE" />'),
            (r"<Video\b[^/]*/>", '<Video title="FAKE" />'),
            (r"<Episode\b[^>]*>.*?</Episode>", '<Episode title="FAKE" />'),
            (r"<Movie\b[^>]*>.*?</Movie>", '<Movie title="FAKE" />'),
        ]
        for pattern, replacement in defensive:
            scrubbed = re.sub(pattern, replacement, scrubbed, flags=re.DOTALL)
    # Synthetic-path scrub: even when the body is "safe", remove a
    # handful of attributes that aren't relevant to the test-stack
    # contract but accumulate noise (last-viewed timestamps, view
    # counts, audience ratings). Field-level so it doesn't touch
    # ratingKey / key / Media / Part / file.
    else:
        synthetic_attr_scrub = [
            r'\s+lastViewedAt="[^"]*"',
            r'\s+viewCount="[^"]*"',
            r'\s+addedAt="[^"]*"',
            r'\s+updatedAt="[^"]*"',
            r'\s+audienceRating="[^"]*"',
            r'\s+userRating="[^"]*"',
        ]
        for pattern in synthetic_attr_scrub:
            scrubbed = re.sub(pattern, "", scrubbed, flags=re.DOTALL)

    response["body"]["string"] = scrubbed.encode("utf-8") if isinstance(raw, bytes) else scrubbed
    return response
