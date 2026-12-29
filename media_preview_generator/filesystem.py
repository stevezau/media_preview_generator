"""Filesystem type of a path, for the "Plex DB must be on this host" rule (SQLite WAL needs a local filesystem),
and what a file on disk is now: gone, or its size and mtime."""

from __future__ import annotations

import ctypes
import os
import stat
import sys
import threading
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import Future, wait
from typing import NamedTuple, TypeVar

# macOS has no /proc/self/mountinfo: there statfs(2) names the mount and its type (``_statfs_mount``), unless a test
# passes a mount table of its own.
_DARWIN = sys.platform == "darwin"
PROC_MOUNTINFO = "/proc/self/mountinfo"
# SQLite's WAL index ("-shm") dead-man-switch byte: every open WAL connection holds a shared lock on it.
SHM_DMS_BYTE = 128

# Docker Desktop shares (fakeowner, grpcfuse, virtiofs) and WSL 9p are network-backed even when they look local. FUSE
# drivers are named one by one, never by the ``fuse.`` prefix: shfs and mergerfs are FUSE over local disks.
NETWORK_FS_TYPES: frozenset[str] = frozenset(
    {
        "nfs",
        "nfs4",
        "cifs",
        "smb3",
        "smbfs",
        "fuse.smbnetfs",
        "ncpfs",
        "9p",
        "fuse.sshfs",
        "sshfs",
        "fuse.ftpfs",
        "fuse.curlftpfs",
        "fuse.rclone",
        "virtiofs",
        "fakeowner",
        "fuse.grpcfuse",
        "ceph",
        "fuse.ceph",
        "fuse.ceph-fuse",
        "glusterfs",
        "fuse.glusterfs",
        "afs",
        "beegfs",
        "davfs",
        "fuse.davfs",
        "fuse.davfs2",
        "lustre",
        "fuse.mfs",
        "fuse.moosefs",
        "fuse.seaweedfs",
        "fuse.juicefs",
        "fuse.s3fs",
        "fuse.gcsfuse",
        "fuse.blobfuse",
        "fuse.ossfs",
        # macOS names for an AFP share and a WebDAV mount (its SMB and NFS shares are smbfs and nfs).
        "afpfs",
        "webdav",
        # Not a mountinfo type (those never hold a space): what the Windows Plex database node reports for a mapped
        # drive or UNC path (``plex_db.winplatform.DRIVE_LABELS``).
        "network drive",
    }
)

# Local disks where SQLite's POSIX locks and shared memory work. unRAID's shfs and mergerfs pools are local but can
# show the same file under two paths (two lock domains); the publisher's lock probe catches that case.
LOCAL_FS_TYPES: frozenset[str] = frozenset(
    {
        "ext2",
        "ext3",
        "ext4",
        "xfs",
        "btrfs",
        "zfs",
        "f2fs",
        "bcachefs",
        "jfs",
        "reiserfs",
        "overlay",
        "tmpfs",
        "fuse.shfs",
        "fuse.mergerfs",
        # macOS: a Mac's own disks, internal or external.
        "apfs",
        "hfs",
    }
)


def _unescape(field: str) -> str:
    return field.replace("\\040", " ").replace("\\011", "\t").replace("\\012", "\n").replace("\\134", "\\")


class _Mount(NamedTuple):
    mount_id: str
    parent_id: str
    mount_point: str
    fs_type: str | None
    root: str
    read_only: bool


# <sys/mount.h>: the f_flags bit of a mount macOS holds read-only.
_MNT_RDONLY = 0x1


def _parse_mountinfo(lines: list[str]) -> list[_Mount]:
    mounts = []
    for line in lines:
        left, sep, right = line.partition(" - ")
        fields = left.split()
        if not sep or len(fields) < 5:
            continue
        type_source_options = right.split()
        fs_type = type_source_options[0] if type_source_options else None
        # ``ro`` is in the mount's own options (a read-only bind mount) or in the filesystem's (after " - ").
        options = [*fields[5:6], *type_source_options[2:3]]
        mounts.append(
            _Mount(
                fields[0],
                fields[1],
                os.path.normpath(_unescape(fields[4])),
                fs_type,
                _unescape(fields[3]),
                any("ro" in column.split(",") for column in options),
            )
        )
    return mounts


def _visible_mounts(mounts: list[_Mount]) -> list[_Mount]:
    """Drop mounts hidden by a later mount on the same mount point, and everything attached inside them."""
    by_id = {m.mount_id: m for m in mounts}
    # An overmount's parent is the mount it covers: same mount point, parent id = covered mount's id.
    covered = {m.parent_id for m in mounts if m.parent_id in by_id and by_id[m.parent_id].mount_point == m.mount_point}

    def reachable(mount: _Mount) -> bool:
        seen = set()
        while mount.parent_id in by_id and mount.mount_id not in seen:
            seen.add(mount.mount_id)
            parent = by_id[mount.parent_id]
            if parent.mount_point != mount.mount_point and parent.mount_id in covered:
                return False
            mount = parent
        return True

    return [m for m in mounts if m.mount_id not in covered and reachable(m)]


class _StatFs(ctypes.Structure):
    """macOS ``struct statfs``, the 64-bit inode layout (``<sys/mount.h>``): 2168 bytes."""

    _fields_ = [
        ("f_bsize", ctypes.c_uint32),
        ("f_iosize", ctypes.c_int32),
        ("f_blocks", ctypes.c_uint64),
        ("f_bfree", ctypes.c_uint64),
        ("f_bavail", ctypes.c_uint64),
        ("f_files", ctypes.c_uint64),
        ("f_ffree", ctypes.c_uint64),
        ("f_fsid", ctypes.c_int32 * 2),
        ("f_owner", ctypes.c_uint32),
        ("f_type", ctypes.c_uint32),
        ("f_flags", ctypes.c_uint32),
        ("f_fssubtype", ctypes.c_uint32),
        ("f_fstypename", ctypes.c_char * 16),
        ("f_mntonname", ctypes.c_char * 1024),
        ("f_mntfromname", ctypes.c_char * 1024),
        ("f_flags_ext", ctypes.c_uint32),
        ("f_reserved", ctypes.c_uint32 * 7),
    ]


def _statfs(path: str) -> _StatFs | None:
    """statfs(2) of ``path`` on macOS; None when it fails."""
    libc = ctypes.CDLL(None, use_errno=True)
    # Apple silicon has only the 64-bit inode layout, as plain statfs; an Intel Mac's Python keeps it under this name.
    call = getattr(libc, "statfs$INODE64", None) or libc.statfs
    call.argtypes = [ctypes.c_char_p, ctypes.POINTER(_StatFs)]
    call.restype = ctypes.c_int
    buf = _StatFs()
    if call(os.fsencode(path), ctypes.byref(buf)) != 0:
        return None
    return buf


def _statfs_mount(path: str) -> _Mount | None:
    buf = _statfs(path)
    if buf is None:
        return None
    fs_type = os.fsdecode(buf.f_fstypename) or None
    # statfs doesn't say which folder of its filesystem a mount shows: root stays "" (mount_root answers None).
    mount_point = os.path.normpath(os.fsdecode(buf.f_mntonname))
    return _Mount("", "", mount_point, fs_type, "", bool(buf.f_flags & _MNT_RDONLY))


def _mount_holding(path: str, mountinfo_path: str) -> _Mount | None:
    if _DARWIN and mountinfo_path == PROC_MOUNTINFO:
        return _statfs_mount(path)
    try:
        # surrogateescape: mount points are bytes; a non-UTF-8 name must still match os.fsdecode()'d paths.
        with open(mountinfo_path, encoding="utf-8", errors="surrogateescape") as fh:
            lines = fh.readlines()
    except OSError:
        return None
    target = os.path.normpath(path)
    best: _Mount | None = None
    for mount in _visible_mounts(_parse_mountinfo(lines)):
        point = mount.mount_point
        bounded = target == point or target.startswith(point.rstrip("/") + "/")
        if bounded and (best is None or len(point) >= len(best.mount_point)):
            best = mount
    return best


def mount_of(path: str, *, mountinfo_path: str = PROC_MOUNTINFO) -> tuple[str, str | None] | None:
    """Return ``(mount point, filesystem type)`` of the visible mount holding ``path``, or None.

    Args:
        path: Absolute path to look up.
        mountinfo_path: The mountinfo file to read (tests pass their own). On macOS the default asks statfs instead.

    Returns:
        The longest visible mount point that contains ``path`` and its type; None when mountinfo can't be read or
        holds no mount containing it.
    """
    found = _mount_holding(path, mountinfo_path)
    return (found.mount_point, found.fs_type) if found else None


def mount_root(path: str, *, mountinfo_path: str = PROC_MOUNTINFO) -> str | None:
    """Return the folder of its own filesystem that the visible mount holding ``path`` shows, or None.

    ``/`` for a whole disk; for a bind mount or a container volume, the folder it was taken from, as that filesystem
    names it (a Docker volume on the host's root disk: ``/var/lib/docker/volumes/<name>/_data``).

    Args:
        path: Absolute path to look up.
        mountinfo_path: The mountinfo file to read (tests pass their own). On macOS the default asks statfs instead.

    Returns:
        The mount's root; None when mountinfo can't be read or holds no mount containing ``path``, and on macOS,
        whose statfs doesn't say.
    """
    found = _mount_holding(path, mountinfo_path)
    return (found.root or None) if found else None


def filesystem_type(path: str, *, mountinfo_path: str = PROC_MOUNTINFO) -> str | None:
    """Return the filesystem type of the visible mount holding ``path``, or None.

    Args:
        path: Absolute path to look up.
        mountinfo_path: The mountinfo file to read (tests pass their own). On macOS the default asks statfs instead.

    Returns:
        The type of the longest visible mount point that contains ``path``; None when mountinfo can't be read.
    """
    found = mount_of(path, mountinfo_path=mountinfo_path)
    return found[1] if found else None


def mount_type_and_read_only(path: str, *, mountinfo_path: str = PROC_MOUNTINFO) -> tuple[str | None, bool] | None:
    """Return ``(filesystem type, read-only)`` of the visible mount holding ``path``, or None.

    Args:
        path: Absolute path to look up, with its symlinks already resolved.
        mountinfo_path: The mountinfo file to read (tests pass their own). On macOS the default asks statfs instead.

    Returns:
        The type of the longest visible mount point that contains ``path``, and whether that mount or its filesystem
        is read-only; None when mountinfo can't be read or holds no mount containing it.
    """
    found = _mount_holding(path, mountinfo_path)
    return (found.fs_type, found.read_only) if found else None


# NAS housekeeping folders (Synology, QNAP, Windows), compared casefolded; they hold no library files.
NAS_FOLDERS = frozenset(
    {
        "#recycle",
        "#snapshot",
        "@eadir",
        "@recycle",
        "@recently-snapshot",
        "$recycle.bin",
        "lost+found",
        "system volume information",
    }
)

T = TypeVar("T")


def read_within(budget_s: float, reads: list[Callable[[], T]]) -> list[T | None]:
    """Do several disk reads at once and answer in time, whatever one stalled network mount does.

    A stalled mount blocks a read in the kernel, where no timeout reaches it. Each read gets a daemon thread, not a
    pool's: a stuck one must hold up neither the answer nor the app's exit.

    Args:
        budget_s: The longest to wait, for all of them together.
        reads: What to run.

    Returns:
        Each read's result, None for one that wasn't done in time. A read that raised raises here.
    """
    futures: list[Future[T]] = []
    for read in reads:
        future: Future[T] = Future()
        futures.append(future)

        def run(read: Callable[[], T] = read, future: Future[T] = future) -> None:
            try:
                future.set_result(read())
            except Exception as exc:
                future.set_exception(exc)

        threading.Thread(target=run, name="disk-read", daemon=True).start()
    wait(futures, timeout=budget_s)
    return [future.result() if future.done() else None for future in futures]


# What the kernel and Docker mount for themselves; none of it holds a user's files.
_SYSTEM_FS_TYPES = frozenset(
    {"proc", "sysfs", "tmpfs", "devtmpfs", "devpts", "mqueue", "cgroup", "cgroup2", "overlay", "nsfs", "securityfs"}
)


def mount_points(*, mountinfo_path: str = PROC_MOUNTINFO) -> list[str]:
    """What is mounted into this container, in mount order, without the system's own.

    The mounts themselves aren't touched, so a stalled one can't hold this up. Some are files, not folders.

    Args:
        mountinfo_path: The mountinfo file to read (tests pass their own).

    Returns:
        The visible mount points; none when mountinfo can't be read, as on macOS.
    """
    try:
        with open(mountinfo_path, encoding="utf-8", errors="surrogateescape") as fh:
            lines = fh.readlines()
    except OSError:
        return []
    return [
        mount.mount_point
        for mount in _visible_mounts(_parse_mountinfo(lines))
        if mount.mount_point != "/" and mount.fs_type not in _SYSTEM_FS_TYPES
    ]


def is_network_filesystem(fs_type: str | None) -> bool:
    """Whether SQLite locking over this filesystem type is unsafe."""
    return bool(fs_type) and fs_type in NETWORK_FS_TYPES


def is_local_filesystem(fs_type: str | None) -> bool:
    """Whether a filesystem type is known to be a local disk (unknown types are not)."""
    return bool(fs_type) and fs_type in LOCAL_FS_TYPES


def disk_identity(path: str) -> tuple[int, int] | None:
    """``(size, mtime_ns)`` of the file at ``path``, to compare with a stored record; None when it can't be stat'd."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


def _holds_entries(folder: str) -> bool:
    try:
        with os.scandir(folder) as entries:
            return next(entries, None) is not None
    except OSError:
        return False


def _nearest_folder_holds_entries(folder: str, floor: str) -> bool:
    """Whether the nearest folder at or above ``folder`` that exists, going no higher than ``floor``, holds entries.

    A deleted series leaves its library folder with the other series in it. A disk mounted inside the library whose
    mount went away leaves an empty mount point where its folders were, a symlinked folder whose target went away is a
    link rather than a folder, and a stale network handle answers with an error: none of them counts.
    """
    current, floor = os.path.normpath(folder), os.path.normpath(floor)
    while True:
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            if current == floor or not current.startswith(floor.rstrip("/") + "/"):
                return False
            current = os.path.dirname(current)
            continue
        except OSError:
            return False
        return stat.S_ISDIR(st.st_mode) and _holds_entries(current)


def gone_from_disk(
    paths: Iterable[str],
    folders: dict[str, bool] | None = None,
    *,
    roots: Mapping[str, Iterable[str]] | None = None,
    trust_roots: bool = False,
    follow_links: bool | None = None,
) -> bool:
    """Whether a file is gone: on none of the local paths it can be at, while a folder of one of them is still there.

    An unmounted library must never look gone: its folders are missing too. A disk whose mount went stale shows an empty
    mount point instead, so with ``roots`` a path whose disk root is missing or empty, or whose folder is that root
    itself (a flat library at a bare mount point), makes the file not gone. A read that fails with another error (a
    stale network file handle) doesn't count as gone either. A hard-mounted share that stalls makes these calls block
    instead of fail.

    With ``trust_roots``, a path whose disk roots all hold entries is gone even when its folder is missing too (a series
    deleted whole takes its season folder with it), as long as the nearest folder above it that still exists, up to its
    deepest root, holds entries. A path without roots, or whose only root is ``/`` (which holds entries whatever is
    mounted), is still judged by its folder. Anything at a path is then there,
    a dangling symlink included (``os.lstat``): a library of symlinks into a remote mount (rclone, zurg) that dropped
    keeps its links, and marking missing files must not take them for deleted. Without it a dangling link is gone, as a
    cached fingerprint is judged.

    A Plex version's file (``plex_db``) is judged with ``trust_roots`` and ``follow_links``: a file replaced by one on
    another disk can take its season folder with it, and waiting for that version would hold its item's markers back
    for good; so would a version behind a dangling link, which can't be decided, so there a dangling link is gone.

    Args:
        paths: The file's local paths, one per mapped disk (a single path where there is one disk).
        folders: Each folder's answer, cached across calls.
        roots: Per path, the disk roots it lies under (its path mapping's local folder, its library's folder); a path
            without an entry is judged by its folder alone.
        trust_roots: Let mounted, non-empty roots stand in for a missing folder (markers.db forgetting deleted files).
        follow_links: Whether a dangling symlink at a path is gone (True) or the file (False); None: the file with
            ``trust_roots``, gone without.

    Returns:
        True when no path holds the file, no disk root of theirs looks unmounted, and at least one of their folders
        exists (with ``trust_roots``, or the nearest existing folder above one holds entries).
    """
    folders = {} if folders is None else folders
    if follow_links is None:
        follow_links = not trust_roots
    read_entry = os.stat if follow_links else os.lstat
    folder_there = False
    for path in paths:
        folder = os.path.dirname(path)
        path_roots = tuple((roots or {}).get(path, ()))
        for root in path_roots:
            if os.path.normpath(folder) == os.path.normpath(root) or not _holds_entries(root):
                return False
        # ``/`` holds entries whatever is mounted, so it never stands in for a missing folder.
        standing_in = [root for root in path_roots if root.strip("/")]
        trusted = trust_roots and bool(standing_in)
        if folders.get(folder) is False and not trusted:
            continue
        try:
            read_entry(path)
            return False
        except FileNotFoundError:
            pass
        except OSError:
            return False
        if folder not in folders:
            folders[folder] = os.path.isdir(folder)
        if folders[folder] or (trusted and _nearest_folder_holds_entries(folder, max(standing_in, key=len))):
            folder_there = True
    return folder_there
