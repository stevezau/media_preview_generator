"""End-to-end test: in-place upgrade does not delete live previews.

Bug shape this test was written to catch (a live regression):

  * Radarr's ``Download`` webhook for an in-place upgrade (same
    filename overwritten with new content) lists the path of the
    OVERWRITTEN file in ``deletedFiles[]``. From Radarr's POV, the
    OLD file at that path is "deleted" — but the path now hosts the
    NEW content.
  * Pre-fix our cleanup happily deleted the new file's sidecars
    because the basename matched the entry in ``deletedFiles[]``.
    The atomic-swap publisher had just written ``Movie.trickplay/``
    and ``Movie-320-10.bif`` next to ``Movie.mkv``; cleanup wiped
    them milliseconds later.
  * The retry queue then re-extracted + re-published, masking the
    data loss in the slow path. Users only noticed when retries
    weren't running (e.g. if BACKOFF exhausted).

Mitigation: the cleanup pass and the deleted-path nudge BOTH skip a
``deleted_path`` if either:
  (a) The file still exists on disk (``os.path.exists`` returns True), OR
  (b) Its basename equals the canonical_path's basename (covers
      path-mapping edge cases where the foreign mount might not be
      visible from this process but still resolves to the live file).

The deleted path here is the live file, so this test reaches guard (a) only. Guard (b) is covered in
``tests/processing/test_multi_server_cleanup.py``.

This test drives that guard end-to-end against the test stack: publish, then dispatch a synthetic
in-place-upgrade webhook, then assert the live artifacts are STILL on disk.

Without the fix, this test would pass-then-fail: artifacts present
after publish, then deleted by the upgrade dispatch's cleanup pass.
"""

from __future__ import annotations

import pytest

from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus
from media_preview_generator.servers import ServerRegistry
from tests.integration.conftest import emby_server, jellyfin_server, movie_path


@pytest.fixture
def upgrade_safety_registry(emby_credentials, jellyfin_credentials, media_root):
    """Both Emby + Jellyfin so we exercise both adapter cleanup paths."""
    return ServerRegistry.from_settings(
        [emby_server(emby_credentials, media_root), jellyfin_server(jellyfin_credentials, media_root)]
    )


@pytest.mark.integration
class TestInPlaceUpgradeDoesNotDeleteLivePreviews:
    """Regression: simulate Radarr's deletedFiles=[same path as new file]
    and assert the live artifacts SURVIVE.

    Pre-fix this test would fail: dispatch publishes BIF + trickplay,
    then cleanup deletes them because the basename matches the
    "deleted" path.
    """

    def test_dispatch_with_deletedfiles_echoing_new_path_preserves_artifacts(
        self,
        upgrade_safety_registry,
        live_config,
        media_root,
    ):
        canonical = movie_path(media_root)
        sidecar = canonical.parent / f"{canonical.stem}-320-5.bif"
        trickplay = canonical.parent / f"{canonical.stem}.trickplay"
        canonical = str(canonical)

        # ----- Step 1: initial publish writes the artifacts -----
        initial = process_canonical_path(
            canonical_path=canonical,
            registry=upgrade_safety_registry,
            config=live_config,
            gpu=None,
            gpu_device_path=None,
        )
        assert initial.status is MultiServerStatus.PUBLISHED, initial.message
        assert sidecar.exists(), "Initial publish failed to write Emby BIF sidecar"
        assert trickplay.exists(), "Initial publish failed to write Jellyfin trickplay dir"

        # Snapshot the artifact mtimes so we can assert they
        # weren't recreated (which would mask the bug — see the
        # docstring's note about retry-queue masking).
        sidecar_inode_pre = sidecar.stat().st_ino
        trickplay_inode_pre = trickplay.stat().st_ino

        # ----- Step 2: dispatch the synthetic in-place upgrade -----
        # ``deletedFiles=[canonical]`` simulates Radarr's payload
        # for an in-place upgrade. Pre-fix this would trigger the
        # cleanup pass to remove the live artifacts because their
        # basenames match the "deleted" path's basename.
        upgrade = process_canonical_path(
            canonical_path=canonical,
            registry=upgrade_safety_registry,
            config=live_config,
            gpu=None,
            gpu_device_path=None,
            deleted_paths=[canonical],
            # Don't schedule retries — we're testing the cleanup
            # pass, not the retry chain.
        )
        assert upgrade.status is not MultiServerStatus.FAILED, upgrade.message

        # ----- Step 3: live artifacts MUST survive -----
        assert sidecar.exists(), (
            "Emby BIF sidecar was deleted by the in-place upgrade dispatch. "
            "The cleanup safety guard (os.path.exists check on deleted_paths) failed — "
            "Radarr's deletedFiles[] echo of the new path tricked us into wiping "
            "the live BIF. This is the regression seen in production."
        )
        assert trickplay.exists(), (
            "Jellyfin trickplay directory was deleted by the in-place upgrade dispatch. "
            "Same root cause as the BIF case — the deleted-path safety guard didn't fire."
        )
        # Inode unchanged → file wasn't deleted-and-recreated by the
        # retry's regenerate. Catches the silent-mask scenario where
        # cleanup deletes, then a publish/retry recreates with the
        # same basename — pre-fix this hid the data-loss for hours.
        assert sidecar.stat().st_ino == sidecar_inode_pre, (
            f"BIF sidecar inode changed ({sidecar_inode_pre} → {sidecar.stat().st_ino}) — "
            f"the file was deleted-and-recreated, masking a real cleanup-deletion bug. "
            f"The in-place upgrade safety guard MUST prevent the deletion entirely; "
            f"recreation by retry is masking, not fixing."
        )
        assert trickplay.stat().st_ino == trickplay_inode_pre, (
            f"Trickplay dir inode changed ({trickplay_inode_pre} → {trickplay.stat().st_ino}) "
            f"— same masking pattern as the BIF case above."
        )
