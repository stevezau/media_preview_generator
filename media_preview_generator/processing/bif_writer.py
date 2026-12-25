"""Pack a folder of JPEG thumbnails into a BIF file."""

import array
import contextlib
import os
import re
import stat
import struct
import time
import uuid
from collections.abc import Callable, Iterator

from loguru import logger

from ..output.temp_files import STALE_WRITE_TEMP_SECONDS, bif_temp_path
from ..utils import (
    JOB_CONTINUES,
    server_log_prefix,
)

# A temp of the same target untouched since before this process started was left behind too, however young: a restart
# cuts a write off and starts that file again at once.
_PROCESS_STARTED = time.time()


def _remove_leftover_temps(bif_filename: str) -> None:
    """Remove the temp files interrupted writes of this BIF left beside it.

    Nothing else removes them from a Plex bundle. Only regular files named like this target's temps are touched:
    another target's, and a young one another worker may be writing, stay. The fixed name without a unique part is
    one no write uses, so it goes whatever its age.

    Args:
        bif_filename: The BIF's final path.
    """
    fixed_name = bif_temp_path(bif_filename)
    with contextlib.suppress(OSError):
        os.remove(fixed_name)
    stem = os.path.basename(fixed_name).removesuffix(".bif-tmp")
    unique_name = re.compile(re.escape(stem) + r"\.[0-9a-f]{32}\.bif-tmp")
    stale_before = max(time.time() - STALE_WRITE_TEMP_SECONDS, _PROCESS_STARTED)
    try:
        with os.scandir(os.path.dirname(fixed_name) or ".") as entries:
            temps = [entry for entry in entries if unique_name.fullmatch(entry.name)]
    except OSError as exc:
        logger.debug("Couldn't look for leftover temp files beside {}: {}", bif_filename, exc)
        return
    for temp in temps:
        try:
            info = temp.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_mtime >= stale_before:
                continue
            os.remove(temp.path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.debug("Couldn't remove the leftover temp file {}: {}", temp.path, exc)
            continue
        logger.info("Removed {}, left by an interrupted preview write", temp.path)


def _keep_owner_and_mode(new_file: str, replaced_file: str) -> None:
    """Give a replacement file the mode and owner of the file it replaces.

    A BIF Plex made itself must stay Plex's. A renamed-in replacement is a new file, so copy them across. A new BIF
    (nothing to replace) keeps the defaults it was created with, as before. Best-effort: a non-root process can't give a
    file away, so it falls back to keeping the group, which is what lets the server read it.

    Args:
        new_file: The freshly written file.
        replaced_file: The path it is about to be renamed over.
    """
    try:
        replaced = os.stat(replaced_file)
    except OSError:
        return
    with contextlib.suppress(OSError):
        os.chmod(new_file, replaced.st_mode & 0o7777)
    if not hasattr(os, "chown"):
        return
    try:
        current = os.stat(new_file)
    except OSError:
        return
    if (current.st_uid, current.st_gid) == (replaced.st_uid, replaced.st_gid):
        return
    try:
        os.chown(new_file, replaced.st_uid, replaced.st_gid)
    except OSError:
        with contextlib.suppress(OSError):
            os.chown(new_file, -1, replaced.st_gid)


@contextlib.contextmanager
def _reading_thumbnails(path: str, images_path: str) -> Iterator[None]:
    """Say once why a thumbnail, or their folder, can't be read; the error still reaches the caller."""
    try:
        yield
    except PermissionError as e:
        logger.error(
            "Can't read {}: permission denied ({}). Check that the user running this app can read {} (in Docker, "
            "check PUID/PGID). The file is skipped. " + JOB_CONTINUES,
            path,
            e,
            images_path,
        )
        raise


def generate_bif(
    bif_filename: str,
    images_path: str,
    *,
    frame_interval: int,
    server_display_name: str | None = None,
    before_publish: Callable[[], None] | None = None,
) -> None:
    """Build a .bif file from thumbnail images.

    Args:
        bif_filename: Path to output .bif file
        images_path: Directory containing .jpg thumbnail images
        frame_interval: Seconds between thumbnails.
        server_display_name: The server the preview is for, named in the log line.
        before_publish: Optional source-stability check run after packing,
            immediately before replacement. Raising preserves the old BIF.

    Raises:
        OSError: A file or folder couldn't be read or written; the publisher says which mount to change.
        ValueError: ``images_path`` holds no thumbnails; nothing is written and the old BIF is kept.

    """
    magic = [0x89, 0x42, 0x49, 0x46, 0x0D, 0x0A, 0x1A, 0x0A]
    version = 0

    with _reading_thumbnails(images_path, images_path):
        images = [img for img in os.listdir(images_path) if os.path.splitext(img)[1] == ".jpg"]
    images.sort()
    if not images:
        # A preview with no thumbnails is worse than the old one: Plex and Emby take it as done.
        raise ValueError(f"no thumbnails in {images_path} to write a preview from")

    # Written beside the target and renamed over it once complete, so a crash or error part-way never leaves a
    # short BIF where Plex/Emby read it.
    _remove_leftover_temps(bif_filename)
    tmp_filename = f"{bif_temp_path(bif_filename).removesuffix('.bif-tmp')}.{uuid.uuid4().hex}.bif-tmp"
    try:
        # Exclusive creation retains normal 0666/umask permissions. A refused write isn't logged here: the publisher
        # that asked knows which mount to name.
        f = open(tmp_filename, "xb")
        with f:
            array.array("B", magic).tofile(f)
            f.write(struct.pack("<I", version))
            f.write(struct.pack("<I", len(images)))
            f.write(struct.pack("<I", 1000 * frame_interval))
            array.array("B", [0x00 for x in range(20, 64)]).tofile(f)

            bif_table_size = 8 + (8 * len(images))
            image_index = 64 + bif_table_size
            timestamp = 0

            # Get the length of each image
            for image in images:
                path = os.path.join(images_path, image)
                with _reading_thumbnails(path, images_path):
                    statinfo = os.stat(path)
                f.write(struct.pack("<I", timestamp))
                f.write(struct.pack("<I", image_index))
                timestamp += 1
                image_index += statinfo.st_size

            f.write(struct.pack("<I", 0xFFFFFFFF))
            f.write(struct.pack("<I", image_index))

            # Now copy the images
            for image in images:
                path = os.path.join(images_path, image)
                with _reading_thumbnails(path, images_path), open(path, "rb") as img_file:
                    data = img_file.read()
                f.write(data)
            f.flush()
            try:
                # Without this a power loss soon after can keep the rename and lose the data (a 0-byte BIF).
                os.fsync(f.fileno())
            except OSError as exc:
                logger.debug("fsync failed for {}: {}", tmp_filename, exc)
        _keep_owner_and_mode(tmp_filename, bif_filename)
        if before_publish is not None:
            before_publish()
        os.replace(tmp_filename, bif_filename)
    except BaseException:
        # The target keeps what it had; only the partial write goes.
        with contextlib.suppress(OSError):
            os.remove(tmp_filename)
        raise
    logger.info(
        "{}Wrote preview file {} ({} thumbnails)", server_log_prefix(server_display_name), bif_filename, len(images)
    )
