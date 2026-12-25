"""Setup shared by the chapter-thumbnail tests."""

from pathlib import Path

from media_preview_generator.output.plex_bundle import PlexBundleAdapter


def existing_bif(plan, registry) -> Path:
    """Put a preview file where the ``plex`` server of ``registry`` keeps it, so only chapter work is left."""
    bif = PlexBundleAdapter.bundle_bif_path(
        registry.get_config("plex").output["plex_config_folder"], plan.target.bundle_hash
    )
    bif.parent.mkdir(parents=True)
    bif.write_bytes(b"existing BIF")
    return bif
