"""REST API behind the Nodes page.

Keys never come back: a node's key is stored, sent to the node, and nothing else. Posting ``****`` keeps it, also for a
new address, as a node that moved is still the same node: whatever answers at an address typed wrong is sent that node's
key. It opens that one node, where a media server's token opens the account, so a new server address asks for its token
again. Every route needs a signed-in session or the API token.
"""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from flask import current_app, jsonify, request
from loguru import logger

from ...app_release import is_release
from ...jobs.group_settings import reconcile_group_settings
from ...nodes import protocol, switch
from ...nodes.client import (
    NodeAuthError,
    NodeClient,
    NodeError,
    NodeProtocolError,
    NodeRequestError,
    NodeStalledError,
    NodeTimeoutError,
    NodeUpdateRunningError,
    unreachable_advice,
)
from ...nodes.link.hub import get_links
from ...nodes.mappings import library_roots, run_test_access, suggested_mappings_for
from ...nodes.readiness import cached_file_checks, node_readiness, to_fix
from ...nodes.registry import (
    STATE_CONNECTING,
    STATE_OFFLINE,
    STATE_UPDATE_NEEDED,
    NodeDetails,
    app_version,
    client_for,
    get_registry,
    legacy_ping,
    library_outcome,
    make_client,
    other_protocol,
    update_refusal,
)
from ...nodes.settings import (
    CONNECTS_NODE,
    find_node,
    is_linked,
    node_mappings,
    node_users,
    normalise_key,
    normalise_mappings,
    normalise_url,
    server_agent,
    validate_node,
)
from ...utils import available_cores
from ..auth import api_token_required
from ..settings_manager import get_settings_manager
from ..worker_rows import THIS_APP, current_worker_rows, work_by_machine
from . import api
from ._helpers import read_json_object

LOG_LINES_MAX = 2000
# The probe error kind beyond the protocol's request-level ones: nothing answered (or a node held this address back).
KIND_UNREACHABLE = "unreachable"
# Why something that answered isn't a node (``error.reason`` next to the protocol kind).
PROBE_THIS_APP = "this_app"
PROBE_OTHER_APP = "other_app"
PROBE_WEB_PAGE = "web_page"
PROBE_NOT_A_NODE = "not_a_node"
# Bounds on what a node sends that is passed on to the browser.
NODE_TEXT_MAX = 500
NODE_LIST_MAX = 64
NODE_DEPTH_MAX = 4
NO_ADDRESS_OR_KEY = "This node connects to the app, so it has no address or key to change."
CHANGED_ELSEWHERE = "This node was changed in another tab. Reload the page, then make your change again."
NODE_REMOVED = "This node was removed in another tab."
# A machine that has no workers.
NO_WORK: dict[str, list] = {"workers": [], "running": []}


def _used_by(node_id: str) -> dict[str, list[dict[str, Any]]]:
    """The worker groups and Plex servers that use the node (:func:`nodes.settings.node_users`)."""
    sm = get_settings_manager()
    return node_users(node_id, sm.worker_groups, sm.get("media_servers"))


def _node_sent(value: object) -> Any:
    """A JSON value a node sent, made safe to pass on to the browser (:func:`protocol.relayed_json`)."""
    return protocol.relayed_json(value, text_max=NODE_TEXT_MAX, entries_max=NODE_LIST_MAX, depth_max=NODE_DEPTH_MAX)


def _edit_tag(record: dict) -> str:
    """A fingerprint of what the node dialog edits: name, address and mappings (never the key).

    The dialog sends back the tag it opened with, so a save from a tab opened before another tab's save is refused
    instead of quietly putting the old values back. The id the node reports isn't in it: the app records that by
    itself, and it must not make a dialog's save look stale.
    """
    edited = [record.get("name"), record.get("url"), record.get("path_mappings")]
    return hashlib.sha256(json.dumps(edited, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _node_row(record: dict, details: NodeDetails | None, work: dict[str, Any]) -> dict[str, Any]:
    """``NODE_ROW`` for one stored node, its live details (None before the registry has it) and what each machine's
    workers do (``work_by_machine``)."""
    view = details.view if details else None
    cpu = details.cpu if details else {}
    return {
        "id": record["id"],
        "name": record.get("name", ""),
        "url": record.get("url", ""),
        "connects": CONNECTS_NODE if is_linked(record) else "address",
        "last_called": _last_called(record),
        "enabled": bool(record.get("enabled", True)),
        "state": view.state if view else "connecting",
        "reason": view.reason if view else "",
        "version": view.version if view else "",
        "roles": list(view.roles) if view else [],
        "platform": _node_sent(details.platform) if details else {},
        "gpus": [_node_sent(dict(g)) for g in details.gpus] if details else [],
        "cpu": {key: protocol.finite_number(cpu.get(key)) for key in ("cores", "load1", "ram_total", "ram_available")},
        "busy": details.busy if details else 0,
        "last_seen": view.last_seen if view else None,
        "checking": bool(view.checking) if view else False,
        "cause": view.cause if view else "",
        # None for a node that can't update itself.
        "update": _node_sent((details.info or {}).get("update")) if details else None,
        "path_mappings": list(record.get("path_mappings") or []),
        "used_by": _used_by(record["id"]),
        "to_fix": _to_fix(record, details),
        "edit_tag": _edit_tag(record),
        **work.get(record["id"], NO_WORK),
    }


def _last_called(record: dict) -> float | None:
    """When a node that calls the app last did; None for one reached by address."""
    if not is_linked(record):
        return None
    return get_links().last_called(record["id"])


def _to_fix(record: dict, details: NodeDetails | None) -> dict[str, int]:
    """The Setup Health counts the card shows, so a "Ready" card still says when its Setup Health has rows to fix.

    The Plex database checks ask the node, so the count uses the last ones its Setup Health tab ran.
    """
    if details is None:
        return {"must_fix": 0, "recommended": 0}
    sm = get_settings_manager()
    envelope = node_readiness(
        details,
        key=str(record.get("key") or ""),
        worker_groups=sm.worker_groups,
        app_version=app_version(),
        node_uid=str(record.get("node_uid") or ""),
        file_checks=cached_file_checks,
    )
    return to_fix(envelope)


def _row_for(node_id: str) -> dict[str, Any] | None:
    record = find_node(get_settings_manager().nodes, node_id)
    if record is None:
        return None
    return _node_row(record, get_registry().details(node_id), work_by_machine(current_worker_rows()))


def _not_found() -> tuple[Any, int]:
    # The page lists only saved nodes, so a node it asks about that isn't saved was removed since it loaded.
    return jsonify({"error": NODE_REMOVED}), 404


def _no_address(record: dict) -> tuple[Any, int] | None:
    """A 400 for a node saved with no address (written by hand), which can't be asked anything; None when it has one."""
    if record.get("url") or is_linked(record):
        return None
    return jsonify({"error": f"{record.get('name') or 'This node'} has no address. Enter it on the Nodes page."}), 400


def _same_address(url: str, record: dict) -> bool:
    """Whether a normalised address is the one the record was saved with."""
    return url == normalise_url(record.get("url"))[0]


def _probe_error(kind: str, message: str, reason: str = "") -> dict[str, Any]:
    """A failed probe; ``reason`` narrows ``kind`` down to what to check (Add node words each one)."""
    error = {"kind": kind, "message": message}
    if reason:
        error["reason"] = reason
    return {"ok": False, "error": error}


def _not_a_node(exc: NodeProtocolError) -> dict[str, Any] | None:
    """The probe's answer when the address is this app (or another copy of it) or a web page, else None."""
    if exc.app_instance:
        own = exc.app_instance == current_app.config.get("APP_INSTANCE_ID")
        return _probe_error(
            protocol.KIND_PROTOCOL,
            "This address is this app itself, not a node."
            if own
            else "This address is another copy of this app, not a node.",
            PROBE_THIS_APP if own else PROBE_OTHER_APP,
        )
    if exc.web_page:
        return _probe_error(protocol.KIND_PROTOCOL, "This address answers with a web page, not a node.", PROBE_WEB_PAGE)
    return None


def _credit_notes(gpus: list[dict]) -> list[dict[str, str]]:
    """One note per GPU whose credits text detection runs on the CPU (known once a credits task has run there)."""
    notes = []
    for gpu in gpus:
        credit = gpu.get("credit_text")
        if isinstance(credit, dict) and credit.get("on_gpu") is False:
            notes.append(
                {
                    "title": "Credits text",
                    "chip": f"CPU on {gpu.get('name') or gpu.get('device') or 'this GPU'}",
                    "message": str(credit.get("reason") or ""),
                }
            )
    return notes


def _probe_info(info: dict) -> dict[str, Any]:
    """The probe's ``info``: ``/v1/info`` projected to what Add node shows, plus whether the versions match."""
    node_block = info.get("node")
    block: dict = node_block if isinstance(node_block, dict) else {}
    roles = [r for r in block.get("roles") or [] if r in protocol.ROLES]
    version = protocol.node_version(info)
    worker = info.get("worker") if isinstance(info.get("worker"), dict) else None
    gpus = [g for g in (worker or {}).get("gpus") or [] if isinstance(g, dict)]
    plex_db = info.get("plex_db")
    return _node_sent(
        {
            "node": {
                "id": str(block.get("id") or "") or None,
                "name": str(block.get("name") or ""),
                "version": version,
                "roles": roles,
            },
            "platform": info.get("platform") if isinstance(info.get("platform"), dict) else {},
            "worker": None
            if worker is None
            else {
                "gpus": gpus,
                "cpu": worker.get("cpu") if isinstance(worker.get("cpu"), dict) else {},
                "temp": worker.get("temp") if isinstance(worker.get("temp"), dict) else {},
                "notes": _credit_notes(gpus),
            },
            "plex_db": plex_db if isinstance(plex_db, dict) else None,
            "version_match": (
                version == app_version() and protocol.same_build(str(block.get("build") or ""), protocol.build_sha())
                if protocol.ROLE_WORKER in roles
                else None
            ),
        }
    )


def _probe(client: NodeClient, url: str, key: str) -> dict[str, Any]:
    """Ask an address what it is, without saving anything: ``{"ok", "info"}`` or ``{"ok": False, "error"}``."""
    from ...plex_db.remote import AGENT_CONNECTED, AGENT_INCOMPATIBLE, AGENT_REJECTED, too_old_reason

    try:
        info = client.info()
    except NodeAuthError:
        return _probe_error(protocol.KIND_AUTH, "The node refused this key.")
    except NodeRequestError as exc:
        return _probe_error(protocol.KIND_REQUEST, str(exc))
    except NodeProtocolError as exc:
        if exc.node is not None:
            block = _node_sent(exc.node)
            answer = _probe_error(protocol.KIND_PROTOCOL, other_protocol("This node", block, app_version())[0])
            answer["error"]["node_version"] = str(block.get("version") or "") or "unknown"
            return answer
        not_a_node = _not_a_node(exc)
        if exc.app_instance and not_a_node is not None:
            return not_a_node
        state, version = legacy_ping(url, key)
        if state == AGENT_REJECTED:
            return _probe_error(protocol.KIND_AUTH, "The Plex database node refused this key.")
        if state not in (AGENT_CONNECTED, AGENT_INCOMPATIBLE):
            return _not_a_node(exc) or _probe_error(
                protocol.KIND_PROTOCOL, "Something else answers at this address, not a node.", PROBE_NOT_A_NODE
            )
        answer = _probe_error(protocol.KIND_PROTOCOL, too_old_reason("This Plex database node", version))
        answer["error"]["node_version"] = version or "unknown"
        return answer
    except NodeError as exc:
        reason = getattr(exc, "reason", "")
        answer = _probe_error(KIND_UNREACHABLE, str(exc), reason)
        answer["error"]["advice"] = unreachable_advice(
            reason, url, connected=isinstance(exc, NodeTimeoutError), stalled=isinstance(exc, NodeStalledError)
        )
        return answer
    return {"ok": True, "info": _probe_info(info)}


def _log_line(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {"time": "", "level": "", "message": str(raw)}
    line = {k: str(raw.get(k) or "") for k in ("time", "level", "message")}
    line["time"] = _in_app_time(raw.get("ts"), line["time"])
    return line


def _in_app_time(ts: object, node_time: str) -> str:
    """A node log line's moment in this app's time zone (as the app's own log reads), ISO 8601 with its offset.

    ``ts`` is epoch seconds; without it, ``time`` with its own offset is read instead. A time that can't be read, or
    lies outside the years a ``datetime`` holds, is passed on as the node wrote it.
    """
    when = None
    if isinstance(ts, int | float) and not isinstance(ts, bool):
        try:
            when = datetime.fromtimestamp(ts, UTC)
        except (OverflowError, ValueError, OSError):  # NaN, infinity, or a moment outside the years 1-9999
            when = None
    if when is None:
        try:
            parsed = datetime.fromisoformat(node_time)
        except ValueError:
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            when = parsed
    try:
        return when.astimezone().isoformat(timespec="seconds") if when is not None else node_time
    except (OverflowError, ValueError, OSError):  # year 1 or 9999 moved past the edge by this app's offset
        return node_time


def _this_app(work: dict[str, Any]) -> dict[str, Any]:
    """The Nodes page's first row: this app's own machine, which isn't a node and is kept out of ``nodes``.

    Args:
        work: What each machine's workers do (``work_by_machine``).

    Returns:
        ``{"gpus", "cpu": {"cores"}, "workers", "running"}``: the GPUs the Workers settings offer, the CPU cores this
        app may use, how many workers each GPU and the CPU have, and the files they hold.
    """
    from ...gpu.cache import ensure_gpu_cache

    gpus = [
        {key: gpu.get(key) for key in ("device", "name", "type", "status", "error")}
        for gpu in ensure_gpu_cache()
        if isinstance(gpu, dict)
    ]
    return {"gpus": gpus, "cpu": {"cores": available_cores()}, **work.get(THIS_APP, NO_WORK)}


def _list_body() -> dict[str, Any]:
    registry = get_registry()
    work = work_by_machine(current_worker_rows())
    rows = [
        _node_row(record, registry.details(record["id"]), work)
        for record in get_settings_manager().nodes
        if record.get("id")
    ]
    version = app_version()
    return {
        "nodes": rows,
        "this_app": _this_app(work),
        "app_version": version,
        "app_commit": protocol.full_build_sha(),
        "app_released": is_release(version),
    }


@api.route("/nodes", methods=["GET"])
@api_token_required
def list_nodes():
    """Every node as ``NODE_ROW``, this app's own machine (``this_app``) and its version."""
    return jsonify(_list_body())


@api.route("/nodes/check", methods=["POST"])
@api_token_required
def check_all_nodes():
    """Start a health check of every node and answer 202 at once with ``GET /nodes``'s answer.

    The checks run in the background (one of a node that doesn't answer takes up to ~40 s): the page reads the list
    again until no row is ``checking``.
    """
    registry = get_registry()
    for record in get_settings_manager().nodes:
        if record.get("id"):
            registry.request_check(record["id"])
    return jsonify(_list_body()), 202


@api.route("/nodes/probe", methods=["POST"])
@api_token_required
def probe_node():
    """Add node step 1: what answers at this address with this key. Nothing is saved."""
    data = read_json_object()
    url, err = normalise_url(data.get("url"))
    if url is None:
        return jsonify({"error": err}), 400
    sm = get_settings_manager()
    record = find_node(sm.nodes, data.get("id")) if data.get("id") else None
    if record is not None and is_linked(record):
        # The key it calls this app with is never sent to an address.
        return jsonify({"error": NO_ADDRESS_OR_KEY}), 400
    key, err = normalise_key(data.get("key"), str((record or {}).get("key") or ""))
    if key is None:
        return jsonify({"error": err}), 400
    client = make_client(url, key)
    result = _probe(client, url, key)
    if not result["ok"]:
        return jsonify(result)
    info = result["info"]
    uid = info["node"]["id"]
    own_id = record["id"] if record else None
    twin = next((n for n in sm.nodes if uid and n.get("node_uid") == uid and n["id"] != own_id), None)
    info["already_added"] = {"id": twin["id"], "name": twin.get("name", "")} if twin else None
    servers = sm.get("media_servers") or []
    info["suggested_path_mappings"] = (
        suggested_mappings_for(client, servers) if protocol.ROLE_WORKER in info["node"]["roles"] else []
    )
    info["media_setup"] = _media_setup(servers)
    return jsonify(result)


def _media_setup(servers: list[dict]) -> dict[str, int]:
    """How many media servers are on and how many libraries they list, so an empty list of rows can say which is
    missing.

    Args:
        servers: The stored ``media_servers`` list.

    Returns:
        ``{"servers": n, "libraries": n}``.
    """
    on = [s for s in servers if isinstance(s, dict) and s.get("enabled", True)]
    libraries = {(root.server_id, root.library_id) for root in library_roots(on)}
    return {"servers": len(on), "libraries": len(libraries)}


def _probed_uid(url: str, key: str) -> str | None:
    """The id of the node answering at an address with this key, or None when none answers as a node."""
    probe = _probe(make_client(url, key), url, key)
    return probe["info"]["node"]["id"] if probe["ok"] else None


def _twin(nodes: list[dict], url: str, uid: str | None) -> dict | None:
    """The saved node at this address, or the one whose id the node answering there reported."""
    return next((n for n in nodes if _same_address(url, n) or (uid and n.get("node_uid") == uid)), None)


def _already_added(twin: dict) -> tuple[Any, int]:
    answer = {"error": f"This node is already added as {twin.get('name')}", "node_id": twin["id"]}
    return jsonify({**answer, "name": twin.get("name", "")}), 409


@api.route("/nodes", methods=["POST"])
@api_token_required
def create_node():
    """Add a node. 409 when the node answering at that address is already added."""
    data = read_json_object()
    sm = get_settings_manager()
    record, err = validate_node({**data, "node_uid": None}, existing=None, others=sm.nodes)
    if record is None:
        return jsonify({"error": err}), 400
    uid = _probed_uid(record["url"], record["key"])
    with sm.locked():
        nodes = sm.nodes
        twin = _twin(nodes, record["url"], uid)
        if twin is not None:
            return _already_added(twin)
        others_err = validate_node(record, existing=None, others=nodes)[1]
        if others_err:
            return jsonify({"error": others_err}), 400
        record["node_uid"] = uid
        nodes.append(record)
        try:
            sm.update_nodes(nodes)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    logger.info("Added node {} at {}", record["name"], record["url"])
    get_registry().report_unavailable(record["id"])
    return jsonify(_row_for(record["id"])), 201


def _refused_edit(existing: dict | None, body: dict) -> tuple[Any, int] | None:
    """Why this edit of a saved node can't go ahead, or None."""
    if existing is None:
        return _not_found()
    loaded_tag = body.get("edit_tag")
    if loaded_tag is not None and loaded_tag != _edit_tag(existing):
        return jsonify({"error": CHANGED_ELSEWHERE}), 409
    if is_linked(existing) and ("url" in body or "key" in body):
        return jsonify({"error": NO_ADDRESS_OR_KEY}), 400
    return None


@api.route("/nodes/<node_id>", methods=["PUT"])
@api_token_required
def update_node(node_id: str):
    """Change a node's name, address, key, on/off switch or mappings.

    With ``edit_tag`` (the row's, as the dialog opened it), a node saved elsewhere since is a 409, not overwritten.
    """
    body = read_json_object()
    data = {k: v for k, v in body.items() if k in ("name", "url", "key", "enabled", "path_mappings")}
    sm = get_settings_manager()
    before = find_node(sm.nodes, node_id)
    refused = _refused_edit(before, body)
    if before is None or refused:
        return refused
    new_url = normalise_url(data["url"])[0] if "url" in data else None
    moving = new_url is not None and not _same_address(new_url, before)
    key = normalise_key(data.get("key"), str(before.get("key") or ""))[0] if moving else None
    # Asked before the lock (it waits on the network); a node at the new address may already be added.
    uid = _probed_uid(new_url, key) if new_url and key else None
    with sm.locked():
        nodes = sm.nodes
        existing = find_node(nodes, node_id)
        # Again: it may have been saved elsewhere while the address was asked.
        refused = _refused_edit(existing, body)
        if existing is None or refused:
            return refused
        others = [n for n in nodes if n is not existing]
        record, err = validate_node(data, existing=existing, others=others)
        if record is None:
            return jsonify({"error": err}), 400
        if not _same_address(record["url"], existing):
            twin = _twin(others, record["url"], uid)
            if twin is not None:
                return _already_added(twin)
        nodes[nodes.index(existing)] = record
        try:
            sm.update_nodes(nodes)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    switch.after_change(existing, record, "on the Nodes page")
    return jsonify(_row_for(node_id))


def _forget_switched_off_choice(sm: Any, node_id: str) -> None:
    """Drop a removed node from the Plex servers that remembered it with their Plex database node switched off, so
    switching one on again asks for a node instead of pointing at one that is gone."""
    servers = copy.deepcopy(sm.get("media_servers") or [])
    changed = False
    for entry in servers:
        agent = server_agent(entry)
        if agent is not None and agent.get("node_id") == node_id:
            agent["node_id"] = None
            changed = True
    if changed:
        sm.set("media_servers", servers)


def _groups_note(groups: list[dict[str, Any]]) -> str:
    """What removing a node did to its worker groups, for the log."""
    left = ", ".join(group["name"] for group in groups if not group["only_node"])
    gone = ", ".join(group["name"] for group in groups if group["only_node"])
    return (f". Taken out of worker groups: {left}" if left else "") + (
        f". Worker groups removed, as they had no other device: {gone}" if gone else ""
    )


@api.route("/nodes/<node_id>", methods=["DELETE"])
@api_token_required
def delete_node(node_id: str):
    """Remove a node and take it out of its worker groups; refused while a Plex server uses it."""
    sm = get_settings_manager()
    with sm.locked():
        existing = find_node(sm.nodes, node_id)
        if existing is None:
            return _not_found()
        used = _used_by(node_id)
        if used["servers"]:
            names = ", ".join(server["name"] or server["id"] for server in used["servers"])
            used_by = [{"kind": "server", **server} for server in used["servers"]]
            return jsonify({"error": f"{existing.get('name')} is still used by {names}", "used_by": used_by}), 409
        try:
            sm.remove_node(node_id)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        from ...markers.inspect import forget_node_capability

        # Before the servers stop naming the node: that is how it finds them. A server pointed at a node with this id
        # again (a restored backup) would otherwise read the gone node's cached Intro & Credits answer.
        forget_node_capability(node_id)
        _forget_switched_off_choice(sm, node_id)
    if is_linked(existing):
        # Its key went with the record; this ends the request it may be waiting on.
        get_links().forget(node_id)
    warning = reconcile_group_settings(sm) if used["groups"] else None
    logger.info("Removed node {}{}", existing.get("name"), _groups_note(used["groups"]))
    return jsonify({"ok": True, **({"warning": warning} if warning else {})})


@api.route("/nodes/<node_id>/check", methods=["POST"])
@api_token_required
def check_node(node_id: str):
    """Start a health check in the background and answer 202 at once with the ``NODE_ROW`` (``checking`` meanwhile)."""
    if get_registry().request_check(node_id) is None:
        return _not_found()
    return jsonify(_row_for(node_id)), 202


@api.route("/nodes/<node_id>/update", methods=["POST"])
@api_token_required
def self_update_node(node_id: str):
    """Ask a node to install this app's version; 202 with the ``NODE_ROW``, the update running on the node."""
    record = find_node(get_settings_manager().nodes, node_id)
    if record is None:
        return _not_found()
    name = record.get("name") or "The node"
    registry = get_registry()
    details = registry.details(node_id)
    if details is None or details.info is None or details.view.state in (STATE_OFFLINE, STATE_CONNECTING):
        reason = details.view.reason if details else ""
        return jsonify({"error": f"Couldn't ask {name}: {reason or 'it has not answered yet'}"}), 502
    commit = protocol.full_build_sha()
    refusal = update_refusal(details, name, commit)
    if refusal:
        return jsonify({"error": refusal}), 409
    version = app_version()
    try:
        answer = client_for(record).update(version, commit)
    except (NodeUpdateRunningError, NodeRequestError) as exc:
        return jsonify({"error": f"Couldn't update {name}: {exc}"}), 409
    except NodeError as exc:
        return jsonify({"error": f"Couldn't ask {name}: {exc}"}), 502
    logger.info("Asked {} to update from {} to {}", name, details.view.version, version)
    registry.record_update(node_id, answer.get("update"))
    return jsonify(_row_for(node_id)), 202


@api.route("/nodes/<node_id>/test-access", methods=["POST"])
@api_token_required
def test_node_access(node_id: str):
    """Sample every enabled library and ask the node to find each file (saved mappings, or the posted ones)."""
    sm = get_settings_manager()
    record = find_node(sm.nodes, node_id)
    if record is None:
        return _not_found()
    no_address = _no_address(record)
    if no_address:
        return no_address
    data = read_json_object(may_be_empty=True)
    if "path_mappings" in data:
        rows, err = normalise_mappings(data["path_mappings"])
        if rows is None:
            return jsonify({"error": err}), 400
        mappings = [protocol.PathMapping.from_json(r) for r in rows]
    else:
        # Saved rows can be hand-edited: the incomplete ones are skipped here as they are everywhere else.
        rows = record.get("path_mappings") or []
        mappings = node_mappings(record)
    try:
        result = run_test_access(
            client_for(record),
            mappings,
            sm.get("media_servers") or [],
            node_name=str(record.get("name") or "This node"),
        )
    except NodeError as exc:
        return jsonify({"error": f"Couldn't ask {record.get('name')}: {exc}"}), 502
    result["media_setup"] = _media_setup(sm.get("media_servers") or [])
    # The page sorts and words the libraries by this, so it can't disagree with the node's status.
    for library in result["libraries"]:
        library["outcome"] = library_outcome(library)
    # The registry keeps a test of rows not saved yet aside, for when exactly those rows are saved.
    get_registry().record_access_result(node_id, result, tested_mappings=rows, tested_url=record["url"])
    return jsonify(result)


@api.route("/nodes/<node_id>/suggested-mappings", methods=["GET"])
@api_token_required
def suggested_node_mappings(node_id: str):
    """Rows to pre-fill for a node with none saved: one per library folder, where the node has it.

    A node added before any library was loaded got no rows in Add node; its Media tab fills them in later from this.
    """
    sm = get_settings_manager()
    record = find_node(sm.nodes, node_id)
    if record is None:
        return _not_found()
    servers = sm.get("media_servers") or []
    rows = suggested_mappings_for(client_for(record), servers)
    return jsonify({"path_mappings": rows, "media_setup": _media_setup(servers)})


@api.route("/nodes/<node_id>/health", methods=["GET"])
@api_token_required
def node_health(node_id: str):
    """The node's Setup Health envelope."""
    sm = get_settings_manager()
    record = find_node(sm.nodes, node_id)
    details = get_registry().details(node_id)
    if record is None or details is None:
        return _not_found()
    envelope = node_readiness(
        details,
        key=str(record.get("key") or ""),
        worker_groups=sm.worker_groups,
        app_version=app_version(),
        app_build=protocol.build_sha(),
        node_uid=str(record.get("node_uid") or ""),
    )
    return jsonify(envelope)


@api.route("/nodes/<node_id>/log", methods=["GET"])
@api_token_required
def node_log(node_id: str):
    """The node's own last N log lines, oldest first, as ``{time, level, message}``."""
    record = find_node(get_settings_manager().nodes, node_id)
    if record is None:
        return _not_found()
    no_address = _no_address(record)
    if no_address:
        return no_address
    try:
        lines = max(1, min(LOG_LINES_MAX, int(request.args.get("lines", 200))))
    except ValueError:
        return jsonify({"error": "lines must be a number"}), 400
    try:
        answer = client_for(record).log(lines)
    except NodeError as exc:
        if isinstance(exc, NodeProtocolError) and exc.node is None:
            # An older Plex helper (the check found one here) has no log to share, which is how it is, not a failure
            # (the page logged a 502 for it). Anything else refusing without a node block isn't a node at all.
            view = get_registry().view(node_id)
            if view is not None and view.state == STATE_UPDATE_NEEDED:
                message = (
                    "This Plex database node is an older release and can't share its log. "
                    "Update it to see its log here."
                )
                return jsonify({"lines": [], "message": message})
            return jsonify({"error": f"Something else answers at {record.get('name')}'s address."}), 502
        return jsonify({"error": f"Couldn't read {record.get('name')}'s log: {exc}"}), 502
    raw = answer.get("lines")
    return jsonify({"lines": [_log_line(line) for line in raw] if isinstance(raw, list) else []})


@api.route("/nodes/<node_id>/rescan-gpus", methods=["POST"])
@api_token_required
def rescan_node_gpus(node_id: str):
    """Ask the node to detect its GPUs again and answer with the fresh ``NODE_ROW`` (502 when it can't be asked)."""
    try:
        view = get_registry().rescan_gpus(node_id)
    except NodeError as exc:
        record = find_node(get_settings_manager().nodes, node_id) or {}
        return jsonify({"error": f"Couldn't ask {record.get('name') or 'the node'}: {exc}"}), 502
    if view is None:
        return _not_found()
    return jsonify(_row_for(node_id))
