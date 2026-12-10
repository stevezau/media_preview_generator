"""install-worker.sh names the model variables of a release whose fetch script can't (5.4.0), and refuses older apps."""

from __future__ import annotations

import importlib.util
import re
import shutil
import sys

import pytest

from tests.nodes.macos_sh import MACOS, ROOT, function_source, run_bash

INSTALLER = MACOS / "install-worker.sh"

pytestmark = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="needs a POSIX bash")


def _textdet_script():
    spec = importlib.util.spec_from_file_location("fetch_textdet_model", ROOT / "scripts" / "fetch_textdet_model.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _table(name: str, models_dir: str) -> tuple[int, str]:
    result = run_bash(
        f'models_dir="{models_dir}"\n{function_source(INSTALLER, "models_env_5_4_0")}\nmodels_env_5_4_0 {name}'
    )
    return result.returncode, result.stdout


def test_the_5_4_0_table_matches_the_current_scripts_variables(tmp_path):
    returncode, stdout = _table("fetch_textdet_model.py", tmp_path.as_posix())
    module = _textdet_script()
    expected = [f"{key}={tmp_path / file if file else tmp_path}" for key, file in module.ENV_FILES.items()]
    assert returncode == 0
    assert stdout.splitlines() == expected


def test_a_script_5_4_0_didnt_have_has_no_table(tmp_path):
    returncode, stdout = _table("fetch_voice_model.py", tmp_path.as_posix())
    assert returncode != 0
    assert stdout == ""


def _at_least(version: str) -> int:
    source = function_source(INSTALLER, "version_at_least")
    return run_bash(f'{source}\nversion_at_least "{version}" 5.4.0').returncode


@pytest.mark.parametrize("version", ["5.4.0", "5.4.1", "5.10.0", "6.0.0", "05.04.00"])
def test_version_at_least_accepts(version):
    assert _at_least(version) == 0


@pytest.mark.parametrize("version", ["5.3.9", "4.99.0", "5.3.10", "0.0.0"])
def test_version_at_least_refuses(version):
    assert _at_least(version) != 0


def test_the_installer_refuses_an_older_app():
    text = INSTALLER.read_text(encoding="utf-8")
    guard = r'version_at_least "\$version" "\$min_version" \\\n\s+\|\| fail "This installer supports app version \$min_version'
    assert re.search(guard, text)
    assert 'readonly min_version="5.4.0"' in text
