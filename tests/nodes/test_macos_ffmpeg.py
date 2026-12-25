"""install-worker.sh installs jellyfin-ffmpeg's portable macOS build and puts it first in the login item's PATH.

The conda-forge FFmpeg the environment used to carry has no zscale, so every HDR10 file failed on macOS nodes.
"""

from __future__ import annotations

import plistlib
import re
import shutil
import sys
from pathlib import Path

import pytest

from tests.nodes.macos_sh import MACOS, function_source, run_bash

INSTALLER = MACOS / "install-worker.sh"

pytestmark = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="needs a POSIX bash")


def _text() -> str:
    return INSTALLER.read_text(encoding="utf-8")


def _pins() -> dict[str, str]:
    return dict(re.findall(r'^readonly (ffmpeg_version|ffmpeg_url|ffmpeg_sha256)="([^"]+)"$', _text(), re.M))


def test_ffmpeg_is_pinned_by_version_and_checksum():
    pins = _pins()
    assert re.fullmatch(r"\d+\.\d+\.\d+-\d+", pins["ffmpeg_version"])
    assert pins["ffmpeg_url"] == (
        "https://github.com/jellyfin/jellyfin-ffmpeg/releases/download/v$ffmpeg_version/"
        "jellyfin-ffmpeg_${ffmpeg_version}_portable_macarm64-gpl.tar.xz"
    )
    assert re.fullmatch(r"[0-9a-f]{64}", pins["ffmpeg_sha256"])
    assert '[[ "$actual" == "$ffmpeg_sha256" ]]' in _text()


def _fake_ffmpeg(
    folder: Path,
    *,
    filters: tuple[str, ...],
    hwaccels: tuple[str, ...],
    ffprobe: bool = True,
    apply_dovi: bool = True,
) -> None:
    """An ``ffmpeg`` that prints a ``-filters`` and ``-hwaccels`` list and ``-h filter=tonemap_videotoolbox`` like
    FFmpeg's, and an ``ffprobe`` that runs."""
    folder.mkdir()
    filter_lines = "\n".join(f" ... {name:<20} V->V       A filter." for name in filters)
    hwaccel_lines = "\n".join(hwaccels)
    option = "   apply_dovi        <boolean>    ..FV....... Apply Dolby Vision metadata" if apply_dovi else ""
    (folder / "ffmpeg").write_text(
        "#!/bin/bash\n"
        'case "$2" in\n'
        f"  -filters) printf '%s\\n' 'Filters:' '  T.. = Timeline support' ' ------' '{filter_lines}' ;;\n"
        f"  -hwaccels) printf '%s\\n' 'Hardware acceleration methods:' '{hwaccel_lines}' ;;\n"
        f"  -h) printf '%s\\n' 'tonemap_videotoolbox AVOptions:' '   tonemap           <int>' '{option}' ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    (folder / "ffmpeg").chmod(0o755)
    if ffprobe:
        (folder / "ffprobe").write_text("#!/bin/bash\necho 'ffprobe version 8'\n", encoding="utf-8")
        (folder / "ffprobe").chmod(0o755)


def _ffmpeg_ready(folder: Path) -> int:
    script = f"set -euo pipefail\n{function_source(INSTALLER, 'ffmpeg_ready')}\nffmpeg_ready '{folder.as_posix()}'"
    return run_bash(script).returncode


JELLYFIN_FILTERS = ("scale_vt", "tonemap", "tonemap_videotoolbox", "zscale")


def test_ffmpeg_ready_when_it_has_videotoolbox_zscale_and_tonemap_videotoolbox(tmp_path):
    _fake_ffmpeg(tmp_path / "ff", filters=JELLYFIN_FILTERS, hwaccels=("videotoolbox",))
    assert _ffmpeg_ready(tmp_path / "ff") == 0


@pytest.mark.parametrize(
    ("filters", "hwaccels", "ffprobe", "apply_dovi"),
    [
        pytest.param(("tonemap", "libplacebo", "tonemap_videotoolbox"), ("videotoolbox",), True, True, id="no_zscale"),
        pytest.param(("tonemap", "zscale"), ("videotoolbox",), True, True, id="no_tonemap_videotoolbox"),
        pytest.param(JELLYFIN_FILTERS, ("videotoolbox",), True, False, id="no_apply_dovi"),
        pytest.param(JELLYFIN_FILTERS, ("vulkan",), True, True, id="no_videotoolbox"),
        pytest.param(JELLYFIN_FILTERS, ("videotoolbox",), False, True, id="no_ffprobe"),
        pytest.param(("zscale_x", "tonemap_videotoolbox2"), ("videotoolbox",), True, True, id="names_only_alike"),
    ],
)
def test_ffmpeg_not_ready(tmp_path, filters, hwaccels, ffprobe, apply_dovi):
    _fake_ffmpeg(tmp_path / "ff", filters=filters, hwaccels=hwaccels, ffprobe=ffprobe, apply_dovi=apply_dovi)
    assert _ffmpeg_ready(tmp_path / "ff") != 0


def test_ffmpeg_not_ready_when_the_folder_is_empty(tmp_path):
    assert _ffmpeg_ready(tmp_path) != 0


def test_the_login_item_puts_jellyfin_ffmpeg_first_in_path(tmp_path):
    text = _text()
    folders = re.findall(r"^readonly ffmpeg_(?:version|root|dir)=.*\n", text, re.M)
    block = re.search(r'^extra="    <key>EnvironmentVariables</key>\n.*?(?=^write_agent )', text, re.M | re.S)
    write = re.search(r'^write_agent "\$src_dir/\$label\.plist" .*\n(?:    .*\n)*', text, re.M)
    assert len(folders) == 3 and block and write
    agent = tmp_path / "label.plist"
    script = (
        "set -euo pipefail\nsource ./_common.sh\n"
        f"install_dir='{tmp_path}/install' env_dir='{tmp_path}/install/env' config_dir=c temp_dir=t port=9494\n"
        f"git_sha= model_env=() label=label log_dir='{tmp_path}' src_dir='{tmp_path}'\n"
        f"{''.join(folders)}{block.group(0)}{write.group(0)}"
    )

    result = run_bash(script)

    assert result.returncode == 0, result.stderr
    path = plistlib.loads(agent.read_bytes())["EnvironmentVariables"]["PATH"].split(":")
    version = _pins()["ffmpeg_version"]
    assert path[:2] == [f"{tmp_path}/install/ffmpeg/{version}", f"{tmp_path}/install/env/bin"]


def test_ffmpeg_is_installed_and_checked_before_the_node_stops():
    text = _text()
    stop = text.index('bootout_agent "$label" || fail "launchd didn\'t stop the running node')
    assert text.index('ffmpeg_ready "$unpacked"') < stop
    assert text.index('if ! mv "$ffmpeg_dir.new" "$ffmpeg_dir"; then') < stop


def test_other_ffmpeg_versions_go_only_once_the_new_node_answers():
    text = _text()
    assert text.index('for other_ffmpeg in "$ffmpeg_root"/*; do') > text.index("done_ok=true")


def test_the_cleanup_keeps_only_the_current_version(tmp_path):
    root = tmp_path / "ffmpeg"
    for name in ("8.1.3-2", "8.1.2-1", "8.1.3-2.new", "8.1.3-2.old"):
        (root / name).mkdir(parents=True)
    loop = re.search(r'^for other_ffmpeg in "\$ffmpeg_root"/\*; do\n.*?^done\n', _text(), re.M | re.S)
    assert loop
    script = f"set -euo pipefail\nffmpeg_root='{root.as_posix()}'\nffmpeg_dir=\"$ffmpeg_root/8.1.3-2\"\n{loop.group(0)}"
    result = run_bash(script)
    assert result.returncode == 0, result.stderr
    assert sorted(p.name for p in root.iterdir()) == ["8.1.3-2"]
