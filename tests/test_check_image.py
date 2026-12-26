"""scripts/check_image.py, run with a fake docker: what it checks and that a bad image fails it."""

import importlib.util
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_image.py"
spec = importlib.util.spec_from_file_location("check_image", SCRIPT)
check_image = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_image)


class FakeDocker:
    """Answers as a good image would; `broken` names one thing that is wrong with it."""

    def __init__(self, broken=None, machine="x86_64"):
        self.broken = broken
        self.machine = machine
        self.calls = []

    def __call__(self, command, **kwargs):
        args = command[1:]
        stdin = kwargs.get("input")
        self.calls.append((args, stdin))
        out, code = "", 0
        if "uname" in args:
            out = self.machine
        elif "sha256sum" in args:
            pins = check_image.model_pins()
            out = "".join(f"{sha}  /app/models/{name}\n" for name, sha in pins.items())
            if self.broken == "model":
                out = out.replace(next(iter(pins.values())), "0" * 64)
        elif args[:2] == ["run", "-d"]:
            out = "abc\n"
        elif args[0] == "inspect":
            out = "exited unhealthy" if self.broken == "health" else "running healthy"
        elif self.broken == "loudness" and stdin == check_image.LOUDNESS:
            code = 1
        elif self.broken == "jellyfin" and stdin == check_image.JELLYFIN_FFMPEG:
            code = 1
        return subprocess.CompletedProcess(command, code, out, "")


def run(monkeypatch, fake, *args):
    monkeypatch.setattr(check_image.subprocess, "run", fake)
    return check_image.main([*args, "image:tag"])


def test_a_good_image_passes_every_check(monkeypatch):
    fake = FakeDocker()
    assert run(monkeypatch, fake, "--platform", "linux/amd64") == 0
    scripts = [stdin for _, stdin in fake.calls if stdin]
    assert scripts == [check_image.LOUDNESS, check_image.VOICE_FFMPEG, check_image.JELLYFIN_FFMPEG]
    assert (["rm", "-f", "-v", "abc"], None) in fake.calls


@pytest.mark.parametrize("broken", ["loudness", "model", "health", "jellyfin"])
def test_a_broken_image_fails(monkeypatch, broken):
    assert run(monkeypatch, FakeDocker(broken), "--platform", "linux/amd64") == 1


def test_the_wrong_architecture_fails(monkeypatch):
    assert run(monkeypatch, FakeDocker(), "--platform", "linux/arm64") == 1


def test_arm64_has_no_jellyfin_ffmpeg_to_check(monkeypatch):
    fake = FakeDocker(machine="aarch64")
    assert run(monkeypatch, fake, "--platform", "linux/arm64") == 0
    assert check_image.JELLYFIN_FFMPEG not in [stdin for _, stdin in fake.calls]


def test_loudness_only_needs_nothing_beside_the_script(monkeypatch):
    fake = FakeDocker()
    monkeypatch.setattr(check_image, "model_pins", lambda: pytest.fail("read the fetch scripts"))
    assert run(monkeypatch, fake, "--platform", "linux/amd64", "--loudness-only") == 0
    assert [stdin for _, stdin in fake.calls if stdin] == [check_image.LOUDNESS]
