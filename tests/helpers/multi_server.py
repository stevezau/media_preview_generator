"""Fakes the multi-server processing tests share: frames, a BifBundle, a media file, server config dicts and a registry."""

from __future__ import annotations

from pathlib import Path

from media_preview_generator.output import BifBundle
from media_preview_generator.servers import Library, ServerRegistry, ServerType


def populate_frames(directory: str | Path, count: int, *, real_images: bool = True) -> None:
    """Create ``count`` JPGs under ``directory``.

    When ``real_images`` is True (default) we write valid Pillow-encoded
    JPGs — the Jellyfin trickplay adapter passes them through Pillow,
    so its tests need decodable inputs. When False we write minimal
    JPEG-magic byte sequences which is enough for the BIF packer that
    only reads file lengths.
    """
    Path(directory).mkdir(parents=True, exist_ok=True)
    if real_images:
        from PIL import Image

        img = Image.new("RGB", (320, 180), (10, 20, 30))
        for i in range(count):
            img.save(Path(directory) / f"{i:05d}.jpg", "JPEG", quality=70)
    else:
        for i in range(count):
            (Path(directory) / f"{i:05d}.jpg").write_bytes(b"\xff\xd8\xff" + b"\x00" * 100)


def make_bif_bundle(canonical_path: str | Path, frame_dir: Path, frame_count: int = 0) -> BifBundle:
    """A 320x180 bundle of one frame every 10 seconds, as an output adapter is handed it."""
    return BifBundle(
        canonical_path=str(canonical_path),
        frame_dir=frame_dir,
        bif_path=None,
        frame_interval=10,
        width=320,
        height=180,
        frame_count=frame_count,
    )


def seed_canonical_file(media_dir: Path, *, name: str = "Test (2024).mkv") -> Path:
    """Create a fake media file so ``os.path.isfile`` passes."""
    media_dir.mkdir(parents=True, exist_ok=True)
    media_file = media_dir / name
    media_file.write_bytes(b"placeholder")
    return media_file


def server_config(
    *,
    server_id: str,
    server_type: ServerType,
    libraries: list[Library],
    output: dict | None = None,
    exclude_paths: list[dict] | None = None,
) -> dict:
    return {
        "id": server_id,
        "type": server_type.value,
        "name": server_id,
        "enabled": True,
        "url": "http://x",
        "auth": {"token": "t", "method": "api_key", "api_key": "k"},
        "libraries": [
            {
                "id": lib.id,
                "name": lib.name,
                "remote_paths": list(lib.remote_paths),
                "enabled": lib.enabled,
            }
            for lib in libraries
        ],
        "exclude_paths": exclude_paths or [],
        "output": output
        or {
            "adapter": {
                ServerType.PLEX: "plex_bundle",
                ServerType.EMBY: "emby_sidecar",
                ServerType.JELLYFIN: "jellyfin_trickplay",
            }[server_type],
            "plex_config_folder": "/cfg",
            "width": 320,
            "frame_interval": 10,
        },
    }


def emby_registry(tmp_path, *, with_plex: bool = False) -> ServerRegistry:
    movies = str(tmp_path / "data" / "movies")
    libraries = [Library(id="1", name="Movies", remote_paths=(movies,), enabled=True)]
    configs = [
        server_config(
            server_id="emby-1",
            server_type=ServerType.EMBY,
            libraries=libraries,
            output={"adapter": "emby_sidecar", "width": 320, "frame_interval": 10},
        )
    ]
    if with_plex:
        configs.append(
            server_config(
                server_id="plex-1",
                server_type=ServerType.PLEX,
                libraries=libraries,
                output={"adapter": "plex_bundle", "plex_config_folder": str(tmp_path / "plex")},
            )
        )
    return ServerRegistry.from_settings(configs)
