"""Entry point of the Plex database node outside Docker (Windows and macOS): the app's Plex database role, running as
the user Plex runs as.

Plex installed on Windows or macOS keeps its database on the machine's own disk, and SQLite's locks only work between
processes on that machine (a Docker Desktop share crosses into a Linux VM), so an app elsewhere can only write markers
through a node running here. This is that node, built into a self-contained folder by ``nodes/windows/plex-db-node.spec``
(started at logon by ``install.ps1``, ``HKCU\\...\\Run``, no admin) or ``nodes/macos/plex-db-node.spec`` (started at
login by ``install.sh``, a launchd agent in ``~/Library/LaunchAgents``).

Its own files (``node.json`` with the node's id and key, ``logs/node.log``, ``loudness-writes.jsonl``: the undo record
of each loudness write) live in :func:`node_config_dir`, which it makes its ``CONFIG_DIR``. Plex's folder is
``PLEX_CONFIG_DIR`` when set, else the one Plex itself uses for this user (``default_plex_config_dir`` of
``winplatform`` or ``macplatform``). It serves with waitress in one process: the role's "one writer at a time"
guarantee is a lock inside that process.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from types import ModuleType

from loguru import logger

# Every interface: the app on another machine is the whole point.
DEFAULT_HOST = "0.0.0.0"  # nosec B104
# nodes.protocol.DEFAULT_PORT, written out: the package is imported only after logging is set up.
DEFAULT_PORT = 9494
# The node's own default (nodes.server.wsgi.DEFAULT_THREADS): an app's workers send a few dozen requests at once, and
# with fewer threads they wait in a queue rather than for Plex's database.
THREADS = 16
# A line bound with this extra goes to the console only (the node's one-time key notice). The same name as
# nodes.server.nodelog.SECRET_EXTRA, written out: the package is imported only after logging is set up.
CONSOLE_ONLY = "node_secret"
# Open files the node asks for on macOS, where a launchd agent starts with 256: the node server takes up to
# wsgi.CONNECTION_LIMIT (1000) connections, plus Plex's database files and the node's own.
MACOS_OPEN_FILES = 2048
IS_MACOS = sys.platform == "darwin"


def node_config_dir() -> str:
    """The node's own id, key and log: ``%LOCALAPPDATA%\\MediaPreviewGenerator\\node`` on Windows,
    ``~/Library/Application Support/MediaPreviewGenerator/node`` on macOS."""
    if IS_MACOS:
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    else:
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser(os.path.join("~", "AppData", "Local"))
    return os.path.join(base, "MediaPreviewGenerator", "node")


def _platform() -> ModuleType:
    """``macplatform`` on macOS, else ``winplatform``: where Plex keeps its folder and its server id."""
    if IS_MACOS:
        from media_preview_generator.nodes.server import macplatform

        return macplatform
    from media_preview_generator.nodes.server import winplatform

    return winplatform


def _raise_open_file_limit() -> None:
    """Lift macOS's soft limit on open files to :data:`MACOS_OPEN_FILES` (within the hard limit)."""
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = MACOS_OPEN_FILES if hard == resource.RLIM_INFINITY else min(MACOS_OPEN_FILES, hard)
    if soft != resource.RLIM_INFINITY and soft < want:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
        except (ValueError, OSError) as exc:
            logger.warning("Couldn't raise the open-file limit from {} to {}: {}", soft, want, exc)


class _ToLoguru(logging.Handler):
    """waitress logs through the standard library; its lines go to the same sinks as the node's own."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        logger.opt(exception=record.exc_info).log(level, "{}: {}", record.name, record.getMessage())


def _log_to(config_dir: str) -> str:
    """Log to ``<config_dir>/logs/node.log`` (and the console when there is one); return the log file's path."""
    log_file = os.path.join(config_dir, "logs", "node.log")
    logger.remove()
    # The Windows windowed build has no console: sys.stderr is None there. Under launchd it goes to /dev/null.
    # diagnose=False: a traceback's variable values could hold the key or a request body.
    if sys.stderr is not None:
        logger.add(sys.stderr, level="INFO", diagnose=False)
    logger.add(
        log_file,
        level="INFO",
        rotation="5 MB",
        retention=3,
        encoding="utf-8",
        diagnose=False,
        filter=lambda record: not record["extra"].get(CONSOLE_ONLY),
    )
    logging.basicConfig(handlers=[_ToLoguru()], level=logging.INFO, force=True)
    return log_file


def _parse(argv: list[str] | None) -> argparse.Namespace:
    system = "macOS" if IS_MACOS else "Windows"
    parser = argparse.ArgumentParser(description=f"Media Preview Generator Plex database node for {system}")
    parser.add_argument("--host", default=os.environ.get("NODE_HOST", DEFAULT_HOST), help="address to listen on")
    parser.add_argument(
        "--port", type=int, default=int(os.environ.get("NODE_PORT", DEFAULT_PORT)), help="port to listen on"
    )
    parser.add_argument(
        "--config-dir", default=os.environ.get("NODE_CONFIG_DIR") or node_config_dir(), help="the node's own folder"
    )
    parser.add_argument("--plex-config-dir", default=os.environ.get("PLEX_CONFIG_DIR"), help="Plex's config folder")
    parser.add_argument("--self-test", action="store_true", help="check the build has what the role needs, then exit")
    parser.add_argument(
        "--undo-loudness",
        action="store_true",
        help="put back the audio tracks this node's loudness writes changed (stop Plex first), then exit",
    )
    parser.add_argument("--dry-run", action="store_true", help="with --undo-loudness: count, change nothing")
    parser.add_argument(
        "--store-key", action="store_true", help="keep NODE_KEY in the node's folder as its key, then exit"
    )
    parser.add_argument("--print-key", action="store_true", help="print the node's key (made now if none), then exit")
    return parser.parse_args(argv)


def self_test() -> int:
    """Import what the Plex database role runs and read a JPEG the way chapter checks do (the build's excludes).

    Returns:
        0 when everything loads.
    """
    import importlib
    import io

    from PIL import Image

    from media_preview_generator.loudness import undo  # noqa: F401
    from media_preview_generator.markers.publishers import plex_chapters, plex_db  # noqa: F401
    from media_preview_generator.nodes.server import app  # noqa: F401

    # The role itself, with voice activity: create_node_app imports it only when it mounts it.
    importlib.import_module("media_preview_generator.nodes.server.plex_db")

    buf = io.BytesIO()
    Image.new("RGB", (2, 2)).save(buf, format="JPEG")
    with Image.open(io.BytesIO(buf.getvalue())) as image:
        image.load()
        if image.format != "JPEG":
            raise SystemExit(f"read back as {image.format}")
    if IS_MACOS:
        from media_preview_generator.markers import fs

        # statfs inside the build: the node's own folder sits on the Mac's disk, so it must read as one.
        home = os.path.expanduser("~")
        if not fs.is_local_filesystem(fs.filesystem_type(home)):
            raise SystemExit(f"{home} reads as {fs.filesystem_type(home)!r}, not a local disk")
        _platform().default_plex_config_dir()
    else:
        _platform().is_local_drive(os.path.abspath(os.sep))
    print("self-test ok")
    return 0


def _plex_folder(args: argparse.Namespace) -> str:
    return args.plex_config_dir or _platform().default_plex_config_dir()


def _recorded_databases(log: str) -> set[str]:
    """The Plex database files the undo record's writes went to (each record names the exact file it changed)."""
    import json

    found = set()
    with open(log, encoding="utf-8") as fh:
        for line in fh:
            try:
                path = json.loads(line)["database"]["path"]
            except (ValueError, TypeError, KeyError):
                continue  # a line cut short, or not a record: loudness.undo judges those
            if isinstance(path, str) and path:
                found.add(path)
    return found


def undo_loudness(args: argparse.Namespace) -> int:
    """Run the loudness undo (``loudness.undo``) on this node's undo record and the Plex database it wrote.

    The Windows and macOS counterpart of running ``python3 -m media_preview_generator.loudness.undo`` in a node's container.
    Without ``--plex-config-dir`` it undoes the database the record names, so a node installed with ``-PlexConfigDir``
    needs nothing more: the undo itself still refuses any file that isn't that exact database.

    Returns:
        The undo's exit code.
    """
    from media_preview_generator.loudness import undo
    from media_preview_generator.loudness.plex_db import write_log_path
    from media_preview_generator.markers.publishers.plex_db import plex_db_path

    log = write_log_path()
    if not os.path.isfile(log):
        print(f"No loudness undo record at {log}: this node hasn't written loudness.", file=sys.stderr)
        return 1
    if args.plex_config_dir:
        db = plex_db_path(args.plex_config_dir)
    else:
        recorded = _recorded_databases(log)
        if len(recorded) > 1:
            print(
                f"The undo record at {log} holds writes to more than one Plex database ({', '.join(sorted(recorded))}). "
                "Add --plex-config-dir with the folder of the one to put back.",
                file=sys.stderr,
            )
            return 2
        db = recorded.pop() if recorded else plex_db_path(_plex_folder(args))
    undo_args = ["--db", db, "--log", log]
    return undo.main([*undo_args, "--dry-run"] if args.dry_run else undo_args)


def keys(args: argparse.Namespace) -> int:
    """``--store-key`` and ``--print-key``: how the macOS and Windows installers handle the key, leaving node.json to
    the node.

    Returns:
        0 when done, 1 when ``--store-key`` has no ``NODE_KEY`` to keep.
    """
    from media_preview_generator.nodes.server import identity

    if args.store_key:
        key = os.environ.get("NODE_KEY", "").strip()
        if not key:
            print("--store-key keeps NODE_KEY, and NODE_KEY isn't set.", file=sys.stderr)
            return 1
        try:
            identity.store_key(args.config_dir, key)
        except SystemExit as exc:
            print(exc, file=sys.stderr)
            return 1
    if args.print_key:
        try:
            print(identity.stored_key(args.config_dir))
        except SystemExit as exc:
            print(exc, file=sys.stderr)
            return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    """Start the node and serve until stopped.

    Args:
        argv: Command-line arguments (default: ``sys.argv[1:]``).

    Returns:
        The process exit code.
    """
    args = _parse(argv)
    if args.self_test:
        return self_test()
    # The loudness undo record (loudness.plex_db.write_log_path) goes to CONFIG_DIR: the node's own folder here, not
    # the container's /config (on Windows \config on whatever drive the node started from, on macOS a folder at the
    # root of the disk).
    os.environ["CONFIG_DIR"] = args.config_dir
    if args.undo_loudness:
        return undo_loudness(args)
    if args.store_key or args.print_key:
        return keys(args)
    os.makedirs(args.config_dir, exist_ok=True)
    log_file = _log_to(args.config_dir)
    if IS_MACOS:
        _raise_open_file_limit()

    # Imported after logging is set up, so an import failure in the windowed build lands in the log file.
    from media_preview_generator.nodes.protocol import ROLE_PLEX_DB

    plex_dir = _plex_folder(args)
    os.environ["PLEX_CONFIG_DIR"] = plex_dir
    os.environ["NODE_ROLES"] = ROLE_PLEX_DB
    logger.info(
        "Plex database node starting: Plex folder {}, node folder {}, log {}", plex_dir, args.config_dir, log_file
    )
    if not os.path.isdir(plex_dir):
        logger.warning(
            "Plex's config folder {} doesn't exist. The node answers but can't open Plex's database. Pass --plex-config-dir with the right folder.",
            plex_dir,
        )

    try:
        from media_preview_generator.nodes.server.app import create_node_app
        from media_preview_generator.nodes.server.wsgi import _host_port, create_node_server

        app = create_node_app(config_dir=args.config_dir, roles=[ROLE_PLEX_DB])
        server = create_node_server(app, host=args.host, port=args.port, threads=THREADS, ident="mpg-plex-db-node")
        logger.info("Listening on http://{} ({} threads)", _host_port(args.host, args.port), THREADS)
        server.run()
    except OSError as exc:
        # Most often a second copy (the logon entry or launchd agent, and a manual start): the port is already taken.
        logger.error(
            "Couldn't listen on {}: {}. Another copy of the node may already be running.",
            _host_port(args.host, args.port),
            exc,
        )
        return 1
    except SystemExit as exc:
        logger.error("The node refused to start: {}", exc)
        return 1
    except Exception:
        logger.exception("The node stopped with an error")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
