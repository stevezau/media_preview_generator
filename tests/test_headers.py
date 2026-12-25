import importlib
import os
import subprocess
import sys
import uuid


def test_default_headers_set_on_import(monkeypatch):
    # Ensure a clean import
    monkeypatch.delenv("PLEXAPI_HEADER_IDENTIFIER", raising=False)
    monkeypatch.delenv("PLEXAPI_HEADER_DEVICE_NAME", raising=False)
    if "media_preview_generator" in list(importlib.sys.modules.keys()):
        importlib.reload(importlib.import_module("media_preview_generator"))
    else:
        importlib.import_module("media_preview_generator")

    expected_identifier = uuid.uuid3(uuid.NAMESPACE_DNS, "PlexGeneratePreviews").hex
    assert os.environ.get("PLEXAPI_HEADER_IDENTIFIER") == expected_identifier
    assert os.environ.get("PLEXAPI_HEADER_DEVICE_NAME") == "PlexGeneratePreviews"


def test_env_overrides_respected(monkeypatch):
    monkeypatch.setenv("PLEXAPI_HEADER_IDENTIFIER", "custom-id")
    monkeypatch.setenv("PLEXAPI_HEADER_DEVICE_NAME", "custom-name")

    # Re-import to apply setdefault logic
    if "media_preview_generator" in list(importlib.sys.modules.keys()):
        importlib.reload(importlib.import_module("media_preview_generator"))
    else:
        importlib.import_module("media_preview_generator")

    assert os.environ.get("PLEXAPI_HEADER_IDENTIFIER") == "custom-id"
    assert os.environ.get("PLEXAPI_HEADER_DEVICE_NAME") == "custom-name"


def test_onnxruntime_usage_reports_are_off_before_it_loads():
    # ONNX Runtime reads the variable once, when it loads, so every process of the app needs it by then. A fresh
    # interpreter: this one has loaded ONNX Runtime already.
    env = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"}
    script = (
        "import os, sys, media_preview_generator\n"
        "assert 'onnxruntime' not in sys.modules\n"
        "print(os.environ.get('ORT_DISABLE_TELEMETRY'))"
    )
    done = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == "1", done.stderr
