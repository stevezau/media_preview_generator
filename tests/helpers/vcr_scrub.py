"""Scrubbers the VCR cassette hooks use (see ``vcr_config`` in tests/conftest.py)."""

from __future__ import annotations

import json
import os
import re
from xml.etree import ElementTree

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


# The library folders of the test stack (``tests/integration``) and of the synthetic media
# (``tests/servers/cassettes/generate_synth_media.sh``).
_STACK_FOLDERS = (
    *(f"{mount}/{library}" for mount in ("/em-media", "/jf-media", "/media") for library in ("Movies", "TV Shows")),
    "/media/synth-chapters",
    "/media/synth-movies",
)
# Every file those scripts make is named "Test ..." or "Synth ...". A folder alone proves nothing: ``/media/Movies`` is
# also a common mount on real servers.
_STACK_FILE_PREFIXES = tuple(f"{folder}/{name} " for folder in _STACK_FOLDERS for name in ("Test", "Synth"))

_NAME_KEYS = ("Name", "name", "Title", "title")
# What a Plex container says about the library it lists.
_CONTAINER_NAME_KEYS = ("librarySectionTitle", "title1", "title2")
# Plex XML attributes that change between recordings and that no contract reads.
_XML_NOISE_ATTRIBUTES = ("lastViewedAt", "viewCount", "addedAt", "updatedAt", "audienceRating", "userRating")

# Jellyfin's ``/MediaSegments`` items carry no path, title or anything else that identifies the library.
_REQUIRED_MEDIA_SEGMENT_KEYS = {"ItemId", "Type", "StartTicks", "EndTicks"}
_ALLOWED_MEDIA_SEGMENT_KEYS = _REQUIRED_MEDIA_SEGMENT_KEYS | {"Id"}

_IDENTITY_SUBSTITUTIONS = (
    # Plex, JSON and XML forms
    (r'"machineIdentifier"\s*:\s*"[^"]+"', '"machineIdentifier":"FAKE_PLEX_MID"'),
    (r'"friendlyName"\s*:\s*"[^"]+"', '"friendlyName":"FAKE_PLEX_NAME"'),
    (r'machineIdentifier="[^"]+"', 'machineIdentifier="FAKE_PLEX_MID"'),
    (r'friendlyName="[^"]+"', 'friendlyName="FAKE_PLEX_NAME"'),
    # Plex's ``GET /`` root identity response (every ``plex.query``/``connect()``
    # call triggers this) carries the recording account's plex.tv email in
    # ``myPlexUsername`` — real PII, not a server fingerprint.
    (r'"myPlexUsername"\s*:\s*"[^"]*"', '"myPlexUsername":"plex-user@example.invalid"'),
    (r'myPlexUsername="[^"]*"', 'myPlexUsername="plex-user@example.invalid"'),
    (r'"countryCode"\s*:\s*"[^"]*"', '"countryCode":"FAKE_COUNTRY"'),
    (r'countryCode="[^"]*"', 'countryCode="FAKE_COUNTRY"'),
    (r'"librarySectionUUID"\s*:\s*"[^"]*"', '"librarySectionUUID":"FAKE_LIBRARY_UUID"'),
    (r'librarySectionUUID="[^"]*"', 'librarySectionUUID="FAKE_LIBRARY_UUID"'),
    # Emby / Jellyfin
    (r'"ServerId"\s*:\s*"[^"]+"', '"ServerId":"FAKE_SERVER_ID"'),
    (r'"ServerName"\s*:\s*"[^"]+"', '"ServerName":"FAKE_SERVER_NAME"'),
    # ``/System/Info`` embeds the recording server's network topology: its WAN and LAN
    # addresses and, via ``WakeOnLanInfo``, the NIC's MAC address.
    (r'"WanAddress"\s*:\s*"[^"]*"', '"WanAddress":"http://FAKE_WAN_IP:0"'),
    (r'"RemoteAddresses"\s*:\s*\[[^\]]*\]', '"RemoteAddresses":["http://FAKE_WAN_IP:0"]'),
    (r'"LocalAddress"\s*:\s*"[^"]*"', '"LocalAddress":"http://FAKE_LAN_IP:0"'),
    (r'"LocalAddresses"\s*:\s*\[[^\]]*\]', '"LocalAddresses":["http://FAKE_LAN_IP:0"]'),
    (r'"MacAddress"\s*:\s*"[^"]*"', '"MacAddress":"FAKE_MAC_ADDRESS"'),
)


def _from_the_test_stack(paths: list[str]) -> bool:
    """Whether there is at least one path and every one is the test stack's."""
    return bool(paths) and all(path in _STACK_FOLDERS or path.startswith(_STACK_FILE_PREFIXES) for path in paths)


def _json_paths(node: object) -> list[str]:
    """Every file or library path anywhere inside a JSON value."""
    if isinstance(node, list):
        return [path for child in node for path in _json_paths(child)]
    if not isinstance(node, dict):
        return []
    paths = []
    for key, value in node.items():
        if key in ("Path", "path", "file") and isinstance(value, str) and value:
            paths.append(value)
        elif key == "Locations" and isinstance(value, list):
            paths.extend(location for location in value if isinstance(location, str))
        else:
            paths.extend(_json_paths(value))
    return paths


def _strip_item_identifiers(item: dict) -> None:
    if "ServerId" in item:
        item["ServerId"] = "FAKE_SERVER_ID"
    if "Etag" in item:
        item["Etag"] = "FAKE_ETAG"
    item.pop("uuid", None)


def _scrub_items(items: list) -> list:
    """The items of a listing that may be recorded.

    An item is kept when all its paths are the test stack's. Two answers have no paths to vouch for them and are
    kept anyway: Jellyfin's ``/MediaSegments``, and an ``/Items?Ids=<id>`` lookup (``item_missing`` with an API key),
    cut to the opaque ``Id`` and ``Type``, because dropping the item would turn "the server has it" into "it's gone".
    """
    query_keys = {pair.split("=", 1)[0] for pair in _last_recorded_request_query.split("&")}
    is_id_lookup = _last_recorded_request_path == "/Items" and query_keys == {"Ids"}
    is_segments = _last_recorded_request_path.startswith("/MediaSegments")
    kept = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if _from_the_test_stack(_json_paths(item)) or (
            is_segments and _REQUIRED_MEDIA_SEGMENT_KEYS <= item.keys() <= _ALLOWED_MEDIA_SEGMENT_KEYS
        ):
            _strip_item_identifiers(item)
            kept.append(item)
        elif is_id_lookup and "Id" in item:
            kept.append({key: item[key] for key in ("Id", "Type") if key in item})
    return kept


def _scrub_plex_container(container: dict) -> None:
    """Scrub the lists of a Plex JSON ``MediaContainer``, and the library's name unless every item stayed."""
    listed = kept_count = 0
    for key, value in container.items():
        if isinstance(value, list) and any(isinstance(item, dict) for item in value):
            kept = _scrub_items(value)
            listed += len(value)
            kept_count += len(kept)
            container[key] = kept
    if kept_count != listed:
        container["size"] = kept_count
    if not listed or kept_count != listed:
        for name in _CONTAINER_NAME_KEYS:
            if container.get(name):
                container[name] = "FAKE"


def _scrub_single_answer(answer: dict) -> dict:
    """Scrub an answer that is one object: an item, a status, or an error.

    With no path there is nothing to judge it by and tests need its other fields, so only its name goes.
    """
    paths = _json_paths(answer)
    if not paths:
        for key in _NAME_KEYS:
            if answer.get(key):
                answer[key] = "FAKE"
    elif not _from_the_test_stack(paths):
        return {"Name": "FAKE"}
    return answer


def _scrub_json(text: str) -> str:
    """Scrub a JSON body; a body that isn't JSON, or needs no change, is returned as it is."""
    try:
        parsed = json.loads(text)
    except ValueError:
        return text
    scrubbed = json.loads(text)
    if isinstance(scrubbed, list):
        scrubbed = _scrub_items(scrubbed)
    elif isinstance(scrubbed, dict):
        # Emby's and Jellyfin's server id. Only the top-level one: Jellyfin nests public Chromecast app ids below it.
        if "/System/Info" in _last_recorded_request_path and "Id" in scrubbed:
            scrubbed["Id"] = "FAKE_SERVER_ID"
        if isinstance(items := scrubbed.get("Items"), list):
            scrubbed["Items"] = _scrub_items(items)
            if len(scrubbed["Items"]) != len(items):
                scrubbed["TotalRecordCount"] = len(scrubbed["Items"])
        elif isinstance(container := scrubbed.get("MediaContainer"), dict):
            _scrub_plex_container(container)
        else:
            scrubbed = _scrub_single_answer(scrubbed)
    return text if scrubbed == parsed else json.dumps(scrubbed)


def _scrub_xml(text: str) -> str:
    """Scrub a Plex XML body; anything else, or a body that needs no change, is returned as it is.

    Each child of the ``MediaContainer`` stays only when all the paths inside it are the test stack's, whatever its
    element name; any other becomes a ``title="FAKE"`` stub.
    """
    try:
        root = ElementTree.fromstring(text.encode("utf-8"))
    except ElementTree.ParseError:
        return text
    if root.tag != "MediaContainer":
        return text
    before = ElementTree.tostring(root)
    children = list(root)
    dropped = 0
    for index, child in enumerate(children):
        paths = [
            value
            for element in child.iter()
            for name, value in element.attrib.items()
            if name in ("Path", "path", "file") and value
        ]
        if _from_the_test_stack(paths):
            _strip_xml_noise(child)
        else:
            stub = ElementTree.Element(child.tag, title="FAKE")
            stub.tail = child.tail
            root[index] = stub
            dropped += 1
    if dropped or not children:
        for name in _CONTAINER_NAME_KEYS:
            if root.get(name):
                root.set(name, "FAKE")
    if ElementTree.tostring(root) == before:
        return text
    declaration = '<?xml version="1.0" encoding="UTF-8"?>\n' if text.startswith("<?xml") else ""
    trailing_space = text[len(text.rstrip()) :]
    return declaration + ElementTree.tostring(root, encoding="unicode") + trailing_space


def _strip_xml_noise(item: ElementTree.Element) -> None:
    for element in item.iter():
        for name in _XML_NOISE_ATTRIBUTES:
            element.attrib.pop(name, None)
        if element.tag == "Directory":
            element.attrib.pop("uuid", None)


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

    Replaces all of the above with FAKE_* placeholders. Listed items are
    kept only when their paths are the test stack's synthetic media, so a
    recording made against a live server by mistake holds none of its
    library.

    Called by vcrpy's ``before_record_response`` hook, at record time and
    again for every stored answer when a cassette is loaded. So it must
    leave its own output unchanged, and a change to it must keep every
    committed cassette replaying.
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

    raw = response.get("body", {}).get("string")
    if not raw:
        return response
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    for pattern, replacement in _IDENTITY_SUBSTITUTIONS:
        text = re.sub(pattern, replacement, text)
    text = _scrub_xml(text) if text.lstrip().startswith("<") else _scrub_json(text)
    response["body"]["string"] = text.encode("utf-8") if isinstance(raw, bytes) else text
    return response
