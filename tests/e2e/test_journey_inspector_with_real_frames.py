"""Backend-real E2E: the Inspector shows the frames of a real BIF file, served by the real route.

The BIF holds one tiny JPEG the browser can decode and lives under the seeded ``plex_config_folder``, one of the roots
the route accepts.
"""

from __future__ import annotations

import re
import struct
from pathlib import Path

import pytest
from playwright.sync_api import BrowserContext, Page, expect

from ._backend import api
from .conftest import reset_shared_backend

# A 1x1 pixel valid JPEG — smallest possible bytes that a browser will
# successfully decode (naturalWidth > 0 after load).
_TINY_JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb0043000806060706"
    "0508070708090a0d160e0d0c0c0d1b13140f161d281f201c1c1c1c20242a"
    "2d2924262d27353138322f342e2c2f2c40455a4c40495445322c505f5345"
    "576e575c536c544f4c4848484e72504a4c50525548484848484854484848"
    "48484848484848ffc0000b080001000101011100ffc4001f000001050101"
    "01010101000000000000000001020304050607080910111200ffc400b510"
    "0002010303020403050504040000017d010203000411051221314106135161"
    "07227114328191a1082342b1c11552d1f02433627282090a161718191a25"
    "262728292a3435363738393a434445464748494a535455565758595a6364"
    "65666768696a737475767778797a838485868788898a92939495969798"
    "999aa2a3a4a5a6a7a8a9aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9ca"
    "d2d3d4d5d6d7d8d9dae1e2e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7f8f9fa"
    "ffda0008010100003f00fbd0ffd9"
)


def _build_real_bif(bif_path: Path, frame_count: int = 5, interval_ms: int = 1000) -> None:
    """Write a real, valid BIF file with N copies of the same JPEG.

    Mirrors the on-disk layout that bif_reader.read_bif_metadata expects.
    """
    bif_path.parent.mkdir(parents=True, exist_ok=True)
    magic = bytes([0x89, 0x42, 0x49, 0x46, 0x0D, 0x0A, 0x1A, 0x0A])
    version = 0
    bif_table_size = 8 + (8 * frame_count)
    image_index = 64 + bif_table_size
    image_size = len(_TINY_JPEG)

    with open(bif_path, "wb") as f:
        f.write(magic)
        f.write(struct.pack("<I", version))
        f.write(struct.pack("<I", frame_count))
        f.write(struct.pack("<I", interval_ms))
        f.write(b"\x00" * (64 - 20))

        # Per-frame index entries.
        offset = image_index
        for i in range(frame_count):
            f.write(struct.pack("<I", i))  # timestamp
            f.write(struct.pack("<I", offset))
            offset += image_size

        # Sentinel + final offset.
        f.write(struct.pack("<I", 0xFFFFFFFF))
        f.write(struct.pack("<I", offset))

        # Image bodies.
        for _ in range(frame_count):
            f.write(_TINY_JPEG)


@pytest.fixture(scope="module")
def real_bif_setup(tmp_path_factory):
    """Seed a config_dir with a real BIF file under plex_config_folder.

    Returns (settings_overrides, bif_absolute_path) — the overrides
    point ``plex_config_folder`` at our temp dir so ``_validate_bif_path``
    accepts the BIF.
    """
    plex_root = tmp_path_factory.mktemp("plex_root")
    bif_path = plex_root / "Media" / "localhost" / "a" / "bcdef.bundle" / "Contents" / "Indexes" / "index-sd.bif"
    _build_real_bif(bif_path, frame_count=5, interval_ms=1000)

    return {"plex_config_folder": str(plex_root)}, str(bif_path)


@pytest.fixture
def backend_real_app_with_bif(_shared_backend_process, real_bif_setup):
    """The module's shared backend, reset and seeded so its Plex config folder holds our BIF."""
    overrides, bif_path = real_bif_setup
    url, config_dir = _shared_backend_process
    reset_shared_backend(url, overrides)
    return (url, config_dir, bif_path)


@pytest.mark.e2e
class TestInspectorWithRealFrames:
    def test_bif_link_renders_real_frames_then_picking_one_loads_it(
        self,
        page: Page,
        context: BrowserContext,
        backend_real_app_with_bif: tuple[str, str, str],
        _shared_backend_cookie: dict,
    ) -> None:
        app_url, _, bif_path = backend_real_app_with_bif
        context.add_cookies([_shared_backend_cookie])

        # Pre-flight: the backend's /api/bif/info endpoint must accept this
        # BIF path through the allow-list. If this fails, the rest of the
        # test would be a wild goose chase chasing JS bugs that don't exist.
        info_resp = api("GET", app_url, "/api/bif/info", params={"path": bif_path})
        assert info_resp.ok, (
            f"Backend's /api/bif/info rejected the seeded BIF at {bif_path}: "
            f"status={info_resp.status_code} body={info_resp.text}"
        )
        info = info_resp.json()
        assert info["frame_count"] == 5, f"BIF metadata wrong: {info}"

        # Now drive the UI: the Inspector opens a bare preview file on its Timeline strip.
        page.goto(f"{app_url}/inspector?bif={bif_path}")
        page.wait_for_load_state("domcontentloaded")

        tiles = page.locator("#inspStrip .insp-tl-frame")
        expect(tiles).to_have_count(5, timeout=5000)
        expect(page.locator("#inspFrameText")).to_have_text("thumbnail 1 of 5 · one every 1 s")
        first = tiles.nth(0).locator("img")
        expect(first).to_have_attribute("src", re.compile(r"/api/bif/frame\?path=.*&index=0$"), timeout=3000)

        # The browser must actually decode the JPEGs (not error). naturalWidth>0 is the canonical "image loaded"
        # signal — without this the test would pass even if the backend served an empty body or a broken JPEG.
        page.wait_for_function(
            "() => { const imgs = Array.from(document.querySelectorAll('#inspStrip .insp-tl-frame img'));"
            "        return imgs.length === 5 && imgs.every(img => img.complete && img.naturalWidth > 0); }",
            timeout=5000,
        )

        # Open frame 3 large, then step to frame 4: the big frame follows and loads each time.
        page.locator("#inspStrip .insp-tl-frame[data-index='3'] .insp-tl-img").click()
        big = page.locator("#inspBigImg")
        expect(big).to_have_attribute("src", re.compile(r"index=3$"))
        page.wait_for_function(
            "() => { const img = document.getElementById('inspBigImg');"
            "        return img && img.complete && img.naturalWidth > 0; }",
            timeout=3000,
        )
        first_src = big.get_attribute("src")
        page.keyboard.press("ArrowRight")
        expect(big).to_have_attribute("src", re.compile(r"index=4$"))
        assert big.get_attribute("src") != first_src
        page.wait_for_function(
            "() => { const img = document.getElementById('inspBigImg');"
            "        return img && img.complete && img.naturalWidth > 0; }",
            timeout=3000,
        )
        expect(page.locator("#inspBigNext")).to_be_disabled()
