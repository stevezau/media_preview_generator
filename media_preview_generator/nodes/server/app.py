"""The node's Flask app: auth, the node routes of protocol 1, and the roles it was started with.

Import discipline: this module loads only Flask, loguru, ``nodes.protocol`` and the small server
modules at import. GPU detection and the ops (FFmpeg, numpy, ONNX) are imported only when the worker role is on, and
the Plex database role only when that role is on, so the slim Plex database builds can run ``create_node_app``.
"""

from __future__ import annotations

import os
import platform
import sys
import time
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from flask import Blueprint, Flask, jsonify, request, send_file
from loguru import logger
from werkzeug.exceptions import HTTPException

from ... import __version__
from ...utils import get_config_dir, node_temp_root
from .. import protocol
from ..link.wire import PLEX_DB_NODE, clean_app_url
from ..protocol import OpFn
from . import access, identity, nodelog, tasks

if TYPE_CHECKING:
    from .link import LinkRunner
    from .self_update import SelfUpdate

# The app's largest requests are tens of KB (a Test access batch with its mapping rows, a film's chapter rows).
# waitress (``wsgi``) and Flask both refuse a larger body before anything is parsed.
MAX_REQUEST_BODY_BYTES = 512 * 1024
ACCESS_CHECK_MAX_FILES = 200
LOG_DEFAULT_LINES = 200
# How much of a protocol header that isn't this node's the refusal repeats back.
PROTOCOL_ECHO_MAX = 32
EXTENSION = "mpg_node"
# ``app.config`` key: how many requests the server in front of the app serves at once (``wsgi.create_node_server``).
SERVER_THREADS = "MPG_NODE_SERVER_THREADS"
# ``FILE__NODE_KEY=/run/secrets/node_key`` sets NODE_KEY to that file's contents (linuxserver's way to pass secrets).
FILE_ENV_PREFIX = "FILE__"
# Read before the node starts (the image's init and wrapper.sh; Python itself reads TZ), so a FILE__ file can't set
# them: they are left alone, and the node's server says so.
CONTAINER_SETTINGS = ("MODE", "PUID", "PGID", "TZ")


@dataclass
class NodeServerState:
    """What one node app holds (``app.extensions["mpg_node"]``)."""

    identity: identity.NodeIdentity
    roles: list[str]
    node_block: dict[str, Any]
    log: nodelog.NodeLogBuffer
    tasks: tasks.TaskTable
    worker_info: Any = None
    plex_db: Any = None  # plex_db.PlexDbRole, imported only when the role is on
    link: LinkRunner | None = None  # on a node that calls the app
    self_update: SelfUpdate | None = None  # on a Mac worker node that can install the app's version itself
    asked_at: float | None = None  # when the app last sent a request with the key (time.monotonic)

    def note_asked(self) -> None:
        """The app sent a request with the key."""
        self.asked_at = time.monotonic()

    def close(self, wait_s: float = 0.0) -> None:
        """Stop the background threads and cancel every task.

        Args:
            wait_s: How long to wait for the cancelled tasks' ops (and their FFmpeg) to stop; a node shutting down
                waits, tests don't.
        """
        self.tasks.close(wait_s)
        if self.worker_info is not None:
            self.worker_info.stop()


def env_from_files(environ: MutableMapping[str, str] | None = None) -> None:
    """Set each ``FILE__<NAME>`` variable's ``<NAME>`` to the contents of the file it names (a Docker secret).

    The main image's s6 init would do this, but the image keeps the container's own environment (``S6_KEEP_ENV``), so
    its copy never reaches the node; the Plex database image has no such init. Whitespace around the value (the
    newline ``echo key > file`` leaves) and a byte-order mark (Notepad's) are dropped. The node's server reads them
    before its port and host (``wsgi``), and :func:`create_node_app` again for the other entry points: a value already
    set from its file is left as it is.

    Args:
        environ: For tests; default ``os.environ``.

    Raises:
        SystemExit: A named file can't be read or holds nothing: the node would otherwise start with a key of its
            own, and the app's every request would be refused.
    """
    environ = os.environ if environ is None else environ
    for var, path in sorted(environ.items()):
        name = var[len(FILE_ENV_PREFIX) :]
        if not var.startswith(FILE_ENV_PREFIX) or not name or name in CONTAINER_SETTINGS:
            continue
        try:
            with open(path, encoding="utf-8-sig") as handle:
                value = handle.read().strip()
        except (OSError, ValueError) as exc:
            reason = getattr(exc, "strerror", None) or type(exc).__name__
            # Never the path: the obvious slip is the value itself (the key) in FILE__NODE_KEY, and this is logged.
            # ``from None`` too: the OSError's own text names the path.
            raise SystemExit(
                f"{var} names a file the node can't read ({reason}). Set it to the path of a file holding {name} "
                f"(or set {name} to the value itself), and let {identity.node_user()} read that file."
            ) from None
        if not value:
            # A secret never filled in (``touch``, ``echo $UNSET > file``): NODE_KEY would be blank, which the node
            # skips for node.json's key without a word.
            raise SystemExit(f"{var} names {path}, which is empty. Put {name} in that file, or set {name} instead.")
        if environ.get(name) == value:
            continue
        environ[name] = value
        logger.info("{} set from {}", name, var)


def _resolve_roles(roles: list[str] | None) -> list[str]:
    raw = roles if roles is not None else identity.named_roles(os.environ)
    chosen: list[str] = []
    for role in (str(r).strip() for r in raw):
        if not role:
            continue
        if role not in protocol.ROLES:
            raise SystemExit(f"NODE_ROLES: unknown role {role!r}; use {' and/or '.join(protocol.ROLES)}.")
        if role not in chosen:
            chosen.append(role)
    if not chosen:
        raise SystemExit(f"NODE_ROLES must name at least one role: {', '.join(protocol.ROLES)}.")
    # Set by the slim Plex database image, which carries no FFmpeg or GPU code: a worker role there would look healthy
    # and fail every file sent to it.
    image_roles = [r.strip() for r in os.environ.get("NODE_IMAGE_ROLES", "").split(",") if r.strip()]
    if image_roles and protocol.ROLE_WORKER in chosen and protocol.ROLE_WORKER not in image_roles:
        raise SystemExit(
            "This image only has the Plex database role; use the main image (with MODE=node) for a worker node."
        )
    return chosen


def _worker_temp_root() -> str:
    """The worker role's temp folder (``NODE_TEMP_DIR``, else the system temp folder's ``mpg-node``), made now.

    Raises:
        SystemExit: It can't be made: a path under a file, a parent the node can't write, or no writable system temp
            folder (a container started with ``--read-only`` and no tmpfs).
    """
    chosen = os.environ.get("NODE_TEMP_DIR", "").strip()
    try:
        root = node_temp_root()
    except OSError as exc:
        raise SystemExit(
            f"The node found no temp folder it can write to ({exc.strerror or exc}). Set NODE_TEMP_DIR to one "
            "(a container started read-only needs a tmpfs or a volume for it)."
        ) from exc
    try:
        os.makedirs(root, exist_ok=True)
    except OSError as exc:
        setting = f"NODE_TEMP_DIR ({root})" if chosen else f"The node's temp folder {root}"
        raise SystemExit(
            f"{setting} can't be made ({exc.strerror or exc}). Set NODE_TEMP_DIR to a folder the node can write to."
        ) from exc
    return root


def _plex_config_dir() -> str:
    """The Plex database role's ``PLEX_CONFIG_DIR``.

    Raises:
        SystemExit: It isn't set.
    """
    folder = os.environ.get("PLEX_CONFIG_DIR", "").strip()
    if not folder:
        raise SystemExit("The Plex database role needs PLEX_CONFIG_DIR: Plex's config folder as this node sees it.")
    return folder


def _check_link_settings(config_dir: str | None) -> None:
    """What a node that calls the app needs before it starts.

    Raises:
        SystemExit: ``APP_URL`` isn't an address, or there is no code and the node hasn't paired yet.
    """
    url, problem = clean_app_url(os.environ["APP_URL"])
    if url is None:
        raise SystemExit(problem)
    if not os.environ.get("NODE_CODE", "").strip() and identity.load_link(config_dir or get_config_dir()) is None:
        raise SystemExit("APP_URL needs NODE_CODE the first time. Open Add node in the app and copy a new command.")


def create_node_app(
    *,
    config_dir: str | None = None,
    roles: list[str] | None = None,
    ops: Mapping[str, OpFn] | None = None,
    key: str | None = None,
    unpolled_expiry_s: float = protocol.TASK_UNPOLLED_EXPIRY_S,
    finished_keep_s: float = protocol.TASK_FINISHED_KEEP_S,
    reap_interval_s: float = tasks.REAP_INTERVAL_S,
) -> Flask:
    """Build the node.

    Args:
        config_dir: Where ``node.json`` lives (default ``CONFIG_DIR``, else ``/config``).
        roles: The roles to serve (default ``NODE_ROLES``, else ``worker``).
        ops: Op name -> function (default ``nodes.server.ops.OPS`` when the worker role is on).
        key: The key the app must send (default ``NODE_KEY``, ``AGENT_TOKEN``, else node.json's).
        unpolled_expiry_s: For tests: drop a running task nobody polled for this long.
        finished_keep_s: For tests: drop a finished task this long after its last poll.
        reap_interval_s: For tests: how often expiry is checked.

    Returns:
        The Flask app.

    Raises:
        SystemExit: A ``FILE__`` variable naming a file it can't read, an unknown role, a bad key, an unreadable
            node.json, the worker role without a temp folder it can make, the Plex database role without
            ``PLEX_CONFIG_DIR``, or an ``APP_URL`` that isn't an address or has never been given a code.
    """
    env_from_files()
    chosen_roles = _resolve_roles(roles)
    worker = protocol.ROLE_WORKER in chosen_roles
    # Each role's needs are settled before the identity, so a node that can't start hasn't spent the one-time notice of
    # its new key.
    plex_config_dir = _plex_config_dir() if protocol.ROLE_PLEX_DB in chosen_roles else None
    # Only the worker role runs tasks: a Plex database node needs no temp folder (it may run with --read-only; the
    # server keeps answers waiting for the app in memory, wsgi.OUTBUF_OVERFLOW_BYTES).
    temp_root = _worker_temp_root() if worker else None
    linked = identity.links_to_app(os.environ, chosen_roles)
    if linked:
        _check_link_settings(config_dir)
    me = identity.load_identity(config_dir, key=key, announce_key=not linked)
    node_block = {
        "id": me.id,
        "name": me.name,
        "version": __version__,
        "build": protocol.build_sha(),
        "protocols": [protocol.NODE_PROTOCOL],
        "roles": list(chosen_roles),
    }

    # static_folder=None: a node serves its API only; Flask's default would add /static/<path:filename>.
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BODY_BYTES
    app.json.sort_keys = False  # type: ignore[attr-defined]  # DefaultJSONProvider has it; the base class does not

    log_buffer = nodelog.install()
    if not linked and os.environ.get("APP_URL", "").strip():
        logger.error("{} APP_URL is ignored.", PLEX_DB_NODE)
    if worker and ops is None:
        from .ops import OPS, load_op_code

        load_op_code()
        ops = OPS
    worker_info = None
    if temp_root is not None:
        from .info import WorkerInfo

        worker_info = WorkerInfo(temp_root=temp_root)
    table = tasks.TaskTable(
        ops if worker and ops is not None else {},
        temp_root=temp_root,
        unpolled_expiry_s=unpolled_expiry_s,
        finished_keep_s=finished_keep_s,
        reap_interval_s=reap_interval_s,
        on_gpu_failed=worker_info.note_gpu_error if worker_info is not None else None,
    )
    if worker_info is not None:
        worker_info.start()
    state = NodeServerState(
        identity=me, roles=chosen_roles, node_block=node_block, log=log_buffer, tasks=table, worker_info=worker_info
    )
    app.extensions[EXTENSION] = state

    # Only a node that calls the app: one added by address would need its new Python let through the firewall, which
    # takes a password at the Mac. NODE_INSTALLER is the macOS installer's word in the login item.
    if sys.platform == "darwin" and worker and linked and os.environ.get("NODE_INSTALLER") == "macos":
        from .self_update import SelfUpdate

        folder = os.path.join(config_dir or get_config_dir(), "update")
        state.self_update = SelfUpdate(folder, table.busy, __version__, node_block["build"])

    app.register_blueprint(_node_blueprint(state, identity.wrong_key_limit(app)))

    if plex_config_dir is not None:
        from . import plex_db

        state.plex_db = plex_db.register_plex_db(
            app, plex_config_dir=plex_config_dir, key=me.key, node_uid=me.id, on_asked=state.note_asked
        )

    logger.info(
        "Node {} ({}) ready: version {}, roles {}, key from {}",
        me.name,
        me.id[:8],
        __version__,
        ", ".join(chosen_roles),
        me.key_source,
    )
    return app


def _node_blueprint(state: NodeServerState, wrong_keys: identity.WrongKeyLimit) -> Blueprint:
    """The node routes. Their auth and protocol checks live on the blueprint, not the app, so the Plex database
    role's routes keep the agent's own header check."""
    bp = Blueprint("node", __name__)
    key_bytes = state.identity.key.encode("utf-8", "surrogateescape")
    node_block = state.node_block
    table = state.tasks

    def answer(body: dict[str, Any] | None = None, status: int = 200, *, ok: bool = True) -> Any:
        return jsonify({"ok": ok, "node": node_block, **(body or {})}), status

    def refuse(kind: str, status: int, message: str = "") -> Any:
        error: dict[str, Any] = {"kind": kind}
        if message:
            error["message"] = message
        return answer({"error": error}, status, ok=False)

    def update_block() -> dict[str, Any]:
        return {} if state.self_update is None else {"update": state.self_update.block()}

    @bp.before_request
    def _guard() -> Any:
        if request.path == protocol.ROUTE_HEALTH:
            return None
        checked = identity.check_caller(
            request.headers.get("Authorization", ""), key_bytes, wrong_keys, request.remote_addr or ""
        )
        if checked.wait_s:
            body, status = refuse(protocol.KIND_RATE_LIMITED, 429)
            return body, status, {"Retry-After": str(checked.wait_s)}
        if not checked.accepted:
            # No reason given. The node block that comes with it is what /v1/health answers without a key.
            return refuse(protocol.KIND_AUTH, 401)
        if request.path in (protocol.ROUTE_STATUS, protocol.ROUTE_PAUSE):
            # This machine's own questions: not the app asking, and the app's switch isn't flipped through itself.
            if request.headers.get(protocol.LINK_HEADER):
                return refuse(protocol.KIND_REQUEST, 403, "This node only answers that on its own machine")
        else:
            state.note_asked()
        asked = request.headers.get(protocol.PROTOCOL_HEADER, "").strip()
        # An app of another protocol can still ask for the update that ends the difference, and follow it.
        if protocol.whole_number(asked) != protocol.NODE_PROTOCOL and request.path != protocol.ROUTE_UPDATE:
            message = (
                f"This node is version {__version__} and speaks node protocol {protocol.NODE_PROTOCOL}; the app "
                f"asked for {asked[:PROTOCOL_ECHO_MAX] or 'none'}."
            )
            return answer(
                {"error": {"kind": protocol.KIND_PROTOCOL, "message": message}, **update_block()}, 409, ok=False
            )
        return None

    @bp.errorhandler(HTTPException)
    def _http_error(exc: HTTPException) -> Any:
        return refuse(protocol.KIND_REQUEST, exc.code or 400, exc.description or exc.name)

    def json_body() -> dict | None:
        try:
            body = request.get_json(silent=True)
        except RecursionError:  # silent=True only covers ValueError; a deeply nested body raises this instead
            return None
        return body if isinstance(body, dict) else None

    def unknown_task() -> Any:
        return refuse(protocol.KIND_UNKNOWN_TASK, 404, "This node doesn't know that task")

    @bp.get(protocol.ROUTE_HEALTH)
    def health() -> Any:
        """Liveness for the container's HEALTHCHECK: no key needed, nothing about the media."""
        body: dict[str, Any] = {"stopping": table.stopping}
        if state.plex_db is not None:
            body["agent"] = state.plex_db.agent_block()
        if state.link is not None:
            body["app"] = state.link.status()
        return answer(body)

    @bp.get(protocol.ROUTE_STATUS)
    def status() -> Any:
        """What this node is doing, for the person at its machine."""
        app_block = None
        if state.link is not None:
            enabled = state.link.enabled
            app_block = {**state.link.status(), "paused": None if enabled is None else not enabled}
        asked_at = state.asked_at
        return answer(
            {
                "name": state.identity.name,
                "version": __version__,
                "roles": state.roles,
                "stopping": table.stopping,
                "running": table.running(),
                "app": app_block,
                "asked_s": None if asked_at is None else round(time.monotonic() - asked_at, 1),
            }
        )

    @bp.post(protocol.ROUTE_PAUSE)
    def pause() -> Any:
        body = json_body()
        paused = body.get("paused") if body is not None else None
        if type(paused) is not bool:
            return refuse(protocol.KIND_REQUEST, 400, 'The request body must be {"paused": true or false}')
        if state.link is None:
            return refuse(
                protocol.KIND_REQUEST, 409, "This node is added by its address. Pause it in the app, on the Nodes page."
            )
        from .link_app import AppProblem

        try:
            enabled = state.link.set_enabled(not paused)
        except AppProblem as problem:
            return refuse(protocol.KIND_FAILED, 502, str(problem))
        return answer({"paused": not enabled})

    @bp.get(protocol.ROUTE_INFO)
    def info() -> Any:
        body: dict[str, Any] = {
            "platform": {"os": platform.system(), "arch": platform.machine(), "python": platform.python_version()},
            # Stopping (SIGTERM): it takes no new task, so the app's check reads it as not ready.
            "stopping": table.stopping,
        }
        if state.worker_info is not None:
            body["worker"] = state.worker_info.block(busy=table.busy(), filled=table.filled_problem())
        if state.plex_db is not None:
            body["plex_db"] = state.plex_db.info_block()
            # The app's health check reads the role's version here (its MIN_AGENT_VERSION rule).
            body["agent"] = state.plex_db.agent_block()
        return answer({**body, **update_block()})

    @bp.post(protocol.ROUTE_UPDATE)
    def self_update() -> Any:
        if state.self_update is None:
            return refuse(protocol.KIND_REQUEST, 400, "This node can't update itself")
        body = json_body()
        if body is None:
            return refuse(protocol.KIND_REQUEST, 400, "The request body must be a JSON object")
        from .self_update import UpdateRunning

        try:
            state.self_update.start(body.get("version"), body.get("commit"))
        except ValueError as exc:
            return refuse(protocol.KIND_REQUEST, 400, str(exc))
        except UpdateRunning as exc:
            error = {"kind": protocol.KIND_FAILED, "message": str(exc)}
            return answer({"error": error, **update_block()}, 409, ok=False)
        return answer(update_block(), 202)

    @bp.post(protocol.ROUTE_GPUS_RESCAN)
    def gpus_rescan() -> Any:
        if state.worker_info is None:
            return refuse(protocol.KIND_REQUEST, 400, "This node has no worker role")
        state.worker_info.rescan()
        return answer(
            {
                "worker": {
                    "gpus": state.worker_info.gpus(),
                    "gpu_error": state.worker_info.gpu_error,
                }
            }
        )

    @bp.post(protocol.ROUTE_ACCESS_CHECK)
    def access_check() -> Any:
        # The roots come from the request, so on a node without the worker role (one beside Plex, maybe Windows with
        # its user's own rights) the route would only list folders for whoever holds the Plex database key.
        if state.worker_info is None:
            return refuse(protocol.KIND_REQUEST, 400, "This node has no worker role")
        body = json_body()
        if body is None:
            return refuse(protocol.KIND_REQUEST, 400, "The request body must be a JSON object")
        try:
            mappings = tasks.parse_mappings(body.get("mapping"))
        except tasks.TaskSpecError as exc:
            return refuse(protocol.KIND_REQUEST, 400, str(exc))
        files = body.get("files")
        if not isinstance(files, list) or len(files) > ACCESS_CHECK_MAX_FILES:
            return refuse(protocol.KIND_REQUEST, 400, f"files must be a list of at most {ACCESS_CHECK_MAX_FILES}")
        results: list[dict[str, Any]] = []
        nearby: dict[str, list[str]] = {}
        for entry in files:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str) or not entry["path"]:
                return refuse(protocol.KIND_REQUEST, 400, "each file needs a path")
            try:
                size = tasks.optional_int(entry, "size")
                mtime_ns = tasks.optional_int(entry, "mtime_ns")
            except tasks.TaskSpecError as exc:
                return refuse(protocol.KIND_REQUEST, 400, str(exc))
            try:
                node_path = access.resolve(entry["path"], size, mtime_ns, mappings)
            except access.NotVisible as exc:
                results.append(
                    {
                        "path": entry["path"],
                        "ok": False,
                        "node_path": exc.node_path,
                        "kind": exc.reason,
                        "message": exc.message,
                    }  # fmt: skip
                )
                if exc.reason == protocol.NOT_VISIBLE_MISSING and exc.node_path:
                    found = access.nearby(exc.node_path, mappings)
                    if found is not None:
                        nearby.setdefault(found[0], found[1])
                continue
            results.append({"path": entry["path"], "ok": True, "node_path": node_path, "kind": None, "message": ""})
        return answer({"results": results, "nearby": nearby})

    @bp.post(protocol.ROUTE_TASKS)
    def start_task() -> Any:
        body = json_body()
        if body is None:
            return refuse(protocol.KIND_REQUEST, 400, "The request body must be a JSON object")
        try:
            task_id = table.start(body)
        except tasks.TaskSpecError as exc:
            return refuse(protocol.KIND_REQUEST, 400, str(exc))
        except tasks.TaskDeletedError as exc:
            return refuse(protocol.KIND_TASK_DELETED, 409, str(exc))
        except tasks.TaskStartError as exc:
            return refuse(protocol.KIND_FAILED, 400, str(exc))
        except tasks.NodeStoppingError as exc:
            return refuse(protocol.KIND_NODE_STOPPING, 503, str(exc))
        return answer({"id": task_id}, 202)

    @bp.get(f"{protocol.ROUTE_TASKS}/<task_id>")
    def poll_task(task_id: str) -> Any:
        raw = request.args.get("log_from", "0").strip()
        log_from = protocol.whole_number(raw.lstrip("-"))
        if log_from is None:
            return refuse(protocol.KIND_REQUEST, 400, "log_from must be a whole number")
        try:
            polled = table.poll(task_id, 0 if raw.startswith("-") else log_from)
        except tasks.NodeStoppingError as exc:
            return refuse(protocol.KIND_NODE_STOPPING, 503, str(exc))
        if polled is None:
            return unknown_task()
        return answer(polled)

    @bp.post(f"{protocol.ROUTE_TASKS}/<task_id>/cancel")
    def cancel_task(task_id: str) -> Any:
        return answer() if table.cancel(task_id) else unknown_task()

    @bp.post(f"{protocol.ROUTE_TASKS}/<task_id>/pause")
    def pause_task(task_id: str) -> Any:
        return answer() if table.set_paused(task_id, True) else unknown_task()

    @bp.post(f"{protocol.ROUTE_TASKS}/<task_id>/resume")
    def resume_task(task_id: str) -> Any:
        return answer() if table.set_paused(task_id, False) else unknown_task()

    @bp.get(f"{protocol.ROUTE_TASKS}/<task_id>/artifact")
    def task_artifact(task_id: str) -> Any:
        try:
            task = table.get(task_id)
        except tasks.NodeStoppingError as exc:
            return refuse(protocol.KIND_NODE_STOPPING, 503, str(exc))
        if task is None:
            return unknown_task()
        path = task.artifact
        if path is None or not os.path.isfile(path):
            return refuse(protocol.KIND_REQUEST, 404, "This task has no artifact")
        return send_file(path, mimetype="application/octet-stream", as_attachment=True,
                         download_name=os.path.basename(path), conditional=False)  # fmt: skip

    @bp.delete(f"{protocol.ROUTE_TASKS}/<task_id>")
    def delete_task(task_id: str) -> Any:
        return answer() if table.delete(task_id) else unknown_task()

    @bp.get(protocol.ROUTE_LOG)
    def node_log() -> Any:
        lines = protocol.whole_number(request.args.get("lines", str(LOG_DEFAULT_LINES)))
        if lines is None:
            return refuse(protocol.KIND_REQUEST, 400, "lines must be a whole number")
        count = max(1, min(lines, nodelog.NODE_LOG_LINES))
        return answer({"lines": state.log.lines(count)})

    return bp
