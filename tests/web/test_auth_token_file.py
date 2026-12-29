"""auth.json: what the app does when the access token's file is missing, damaged, unreadable or can't be written."""

import builtins
import errno
import json

import pytest
from loguru import logger

from media_preview_generator.web import auth
from tests.helpers.sign_in import sign_in

OLD_TOKEN = "old-token-0000000000"
NEW_TOKEN = "new-token-1111111111"

DAMAGED = {
    "cut_short": b'{"token": "old-token-00',
    "empty": b"",
    "list": b"[]",
    "text": b'"x"',
    "not_utf8": b'{"token": "\xff\xfe"}',
    "no_token": b"{}",
    "empty_token": b'{"token": ""}',
    "blank_token": b'{"token": "        "}',
    "number_token": b'{"token": 12345678}',
}


@pytest.fixture(autouse=True)
def auth_file(tmp_path, monkeypatch):
    monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
    path = tmp_path / "auth.json"
    monkeypatch.setattr(auth, "AUTH_FILE", str(path))
    return path


@pytest.fixture
def log_lines():
    lines: list[str] = []
    sink = logger.add(lines.append, format="{level}|{message}", level="DEBUG")
    yield lines
    logger.remove(sink)


@pytest.fixture
def unwritable(monkeypatch):
    """The config folder refuses every write, as a read-only mount does."""

    def refuse(filepath, data, **kwargs):
        raise OSError(errno.EROFS, "Read-only file system", f"{filepath}.tmp")

    monkeypatch.setattr(auth, "atomic_json_save", refuse)


@pytest.fixture
def make_unreadable(auth_file, monkeypatch):
    """Make reading auth.json fail as another owner's file does, whoever the tests run as; call with False to end it."""
    denied = {"now": False}
    real_open = builtins.open

    def guarded(path, *args, **kwargs):
        if denied["now"] and str(path) == str(auth_file):
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded)

    def switch(on: bool = True) -> None:
        denied["now"] = on

    return switch


def _write(path, token: str) -> None:
    path.write_text(json.dumps({"token": token}))


def _copies(path) -> list:
    return sorted(path.parent.glob("auth.json.*.bak"))


class TestMissingFile:
    def test_a_token_is_made_and_saved_privately(self, auth_file):
        token = auth.get_auth_token()

        assert json.loads(auth_file.read_text()) == {"token": token, "generated": True}
        assert auth_file.stat().st_mode & 0o777 == 0o600
        assert auth.get_auth_token() == token

    def test_deleting_the_file_gives_a_new_token(self, auth_file):
        _write(auth_file, OLD_TOKEN)
        assert auth.get_auth_token() == OLD_TOKEN
        auth_file.unlink()

        token = auth.get_auth_token()

        assert token != OLD_TOKEN
        assert auth.validate_token(OLD_TOKEN) is False
        assert json.loads(auth_file.read_text()) == {"token": token, "generated": True}

    def test_an_edit_while_the_app_runs_is_followed(self, auth_file):
        _write(auth_file, OLD_TOKEN)
        assert auth.get_auth_token() == OLD_TOKEN

        _write(auth_file, NEW_TOKEN)

        assert auth.get_auth_token() == NEW_TOKEN


class TestDamagedFile:
    @pytest.mark.parametrize("content", DAMAGED.values(), ids=DAMAGED.keys())
    def test_a_new_token_is_saved_and_the_old_file_kept(self, auth_file, log_lines, content):
        auth_file.write_bytes(content)

        token = auth.get_auth_token()

        assert token
        # Not "generated": the damaged file may have held a token somebody chose, so the first visitor can't replace it.
        assert json.loads(auth_file.read_text()) == {"token": token, "generated": False}
        assert auth.get_auth_token() == token
        assert [copy.read_bytes() for copy in _copies(auth_file)] == [content]
        assert sum(line.startswith("WARNING|") and ".bak" in line for line in log_lines) == 1

    def test_the_token_in_use_stays_while_the_file_is_half_written(self, auth_file, log_lines):
        # An editor or a copy empties the file before it writes the new contents.
        _write(auth_file, OLD_TOKEN)
        assert auth.validate_token(OLD_TOKEN)

        auth_file.write_bytes(DAMAGED["empty"])
        during = [auth.validate_token(OLD_TOKEN) for _ in range(2)]

        assert during == [True, True]
        assert auth_file.read_bytes() == b""
        assert sum(line.startswith("ERROR|") for line in log_lines) == 1
        _write(auth_file, NEW_TOKEN)
        assert auth.get_auth_token() == NEW_TOKEN

    def test_no_empty_token_ever_signs_in(self, auth_file):
        auth_file.write_bytes(DAMAGED["empty_token"])

        assert auth.validate_token("") is False

    def test_a_token_change_keeps_the_old_file_too(self, auth_file):
        auth_file.write_bytes(DAMAGED["cut_short"])

        auth.regenerate_token()

        assert [copy.read_bytes() for copy in _copies(auth_file)] == [DAMAGED["cut_short"]]
        assert auth.validate_token(json.loads(auth_file.read_text())["token"])

    def test_a_folder_that_cannot_be_written_gives_one_token_and_no_pile_of_copies(
        self, auth_file, unwritable, monkeypatch
    ):
        copied: list[str] = []
        monkeypatch.setattr(auth, "backup_file", copied.append)
        auth_file.write_bytes(DAMAGED["cut_short"])

        tokens = {auth.get_auth_token() for _ in range(3)}

        assert len(tokens) == 1
        assert auth_file.read_bytes() == DAMAGED["cut_short"]
        assert copied == [str(auth_file)]


class TestUnreadableFile:
    def test_no_token_signs_in_and_the_file_is_left_alone(self, auth_file, make_unreadable, log_lines):
        _write(auth_file, OLD_TOKEN)
        make_unreadable()

        assert auth.get_auth_token() is None
        assert auth.validate_token(OLD_TOKEN) is False
        assert auth.validate_token("") is False
        assert auth.needs_first_token() is False

        make_unreadable(False)
        assert json.loads(auth_file.read_text()) == {"token": OLD_TOKEN}
        assert _copies(auth_file) == []
        errors = [line for line in log_lines if line.startswith("ERROR|")]
        assert len(errors) == 1, "one line, not one for every request"
        assert str(auth_file) in errors[0] and "Permission denied" in errors[0] and "WEB_AUTH_TOKEN" in errors[0]

    def test_the_token_read_before_still_works(self, auth_file, make_unreadable):
        _write(auth_file, OLD_TOKEN)
        assert auth.validate_token(OLD_TOKEN)

        make_unreadable()

        assert auth.validate_token(OLD_TOKEN)
        assert not auth.validate_token(NEW_TOKEN)

    def test_a_second_failure_is_logged_again(self, auth_file, make_unreadable, log_lines):
        _write(auth_file, OLD_TOKEN)
        for unreadable in (True, False, True):
            make_unreadable(unreadable)
            auth.get_auth_token()

        assert sum(line.startswith("ERROR|") for line in log_lines) == 2

    def test_a_folder_in_its_place_is_left_alone(self, auth_file):
        # What Docker makes when auth.json itself is mapped and doesn't exist on the host.
        auth_file.mkdir()

        assert auth.get_auth_token() is None
        assert auth_file.is_dir()

    def test_a_token_change_is_refused(self, auth_file, make_unreadable):
        _write(auth_file, OLD_TOKEN)
        make_unreadable()

        result = auth.set_auth_token(NEW_TOKEN)
        with pytest.raises(auth.TokenNotSavedError):
            auth.regenerate_token()

        assert result["success"] is False
        assert "Permission denied" in result["error"]
        make_unreadable(False)
        assert json.loads(auth_file.read_text()) == {"token": OLD_TOKEN}

    def test_the_app_starts_and_logs_why(self, auth_file, make_unreadable, log_lines):
        _write(auth_file, OLD_TOKEN)
        make_unreadable()

        auth.log_token_on_startup()

        assert any("Permission denied" in line for line in log_lines)
        assert not any("Token:" in line for line in log_lines)


@pytest.mark.usefixtures("unwritable")
class TestUnwritableFolder:
    def test_one_token_lasts_until_the_app_stops(self, auth_file, log_lines):
        token = auth.get_auth_token()

        assert auth.get_auth_token() == token
        assert auth.validate_token(token)
        errors = [line for line in log_lines if line.startswith("ERROR|")]
        assert len(errors) == 1
        assert "Read-only file system" in errors[0] and "WEB_AUTH_TOKEN" in errors[0]
        assert token not in "".join(log_lines)

    def test_the_start_up_log_points_at_no_file(self, log_lines):
        auth.log_token_on_startup()

        log = "".join(log_lines)
        assert "not saved" in log
        assert "Read the full token" not in log

    def test_a_token_written_to_the_file_takes_over(self, auth_file):
        made = auth.get_auth_token()

        _write(auth_file, NEW_TOKEN)

        assert auth.get_auth_token() == NEW_TOKEN
        assert auth.validate_token(made) is False

    def test_set_reports_the_failure_and_the_old_token_stays(self, auth_file):
        _write(auth_file, OLD_TOKEN)

        result = auth.set_auth_token(NEW_TOKEN)

        assert result["success"] is False
        assert str(auth_file) in result["error"] and "Read-only file system" in result["error"]
        assert auth.validate_token(OLD_TOKEN)
        assert not auth.validate_token(NEW_TOKEN)

    def test_regenerate_raises_and_the_old_token_stays(self, auth_file):
        _write(auth_file, OLD_TOKEN)

        with pytest.raises(auth.TokenNotSavedError, match="Read-only file system"):
            auth.regenerate_token()

        assert auth.validate_token(OLD_TOKEN)


class TestTokenRoutesWhenTheSaveFails:
    @pytest.fixture
    def signed_in_client(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        client.application.config["WTF_CSRF_ENABLED"] = False  # CSRF has its own tests: tests/web/test_csrf.py
        get_settings_manager().set("setup_complete", True)
        sign_in(client)
        return client

    def test_set_answers_the_reason_and_keeps_the_session(self, signed_in_client, unwritable):
        old = auth.get_auth_token()

        resp = signed_in_client.post("/api/token/set", json={"token": NEW_TOKEN, "confirm_token": NEW_TOKEN})

        assert resp.status_code == 400
        body = resp.get_json()
        assert body["success"] is False
        assert "Read-only file system" in body["error"]
        assert auth.validate_token(old)
        assert signed_in_client.get("/api/jobs").status_code == 200

    def test_regenerate_answers_the_reason_and_keeps_the_session(self, signed_in_client, unwritable):
        old = auth.get_auth_token()

        resp = signed_in_client.post("/api/token/regenerate")

        assert resp.status_code == 500
        body = resp.get_json()
        assert body["success"] is False
        assert "Couldn't save the access token" in body["error"] and "Read-only file system" in body["error"]
        assert auth.validate_token(old)
        assert signed_in_client.get("/api/jobs").status_code == 200


class TestTokenText:
    def test_spaces_around_a_new_token_are_dropped(self, auth_file):
        assert auth.set_auth_token("  padded-token-1 \n") == {"success": True}

        assert json.loads(auth_file.read_text()) == {"token": "padded-token-1", "generated": False}

    @pytest.mark.parametrize("supplied", ["padded-token-1", " padded-token-1 "])
    def test_a_token_saved_with_spaces_works_with_and_without_them(self, auth_file, supplied):
        _write(auth_file, " padded-token-1 ")

        assert auth.get_auth_token() == "padded-token-1"
        assert auth.validate_token(supplied)

    @pytest.mark.parametrize(
        ("token", "reason"),
        [
            pytest.param("        ", "at least 8 characters", id="spaces"),
            pytest.param("  short  ", "at least 8 characters", id="short-once-trimmed"),
            pytest.param(12345678, "must be text", id="number"),
            pytest.param(None, "must be text", id="missing"),
            pytest.param(["12345678"], "must be text", id="list"),
        ],
    )
    def test_what_is_not_a_token_is_refused(self, auth_file, token, reason):
        _write(auth_file, OLD_TOKEN)

        result = auth.set_auth_token(token)

        assert result["success"] is False
        assert reason in result["error"]
        assert json.loads(auth_file.read_text()) == {"token": OLD_TOKEN}

    def test_half_a_surrogate_pair_is_a_wrong_token_not_an_error(self, auth_file):
        _write(auth_file, OLD_TOKEN)

        assert auth.validate_token("\ud800") is False


@pytest.mark.parametrize(
    ("token", "shown"),
    [
        pytest.param("", "****", id="none"),
        pytest.param("12345", "****", id="shorter-than-the-minimum"),
        pytest.param("12345678901", "****", id="fewer-than-8-would-stay-hidden"),
        pytest.param("123456789012", "****9012", id="8-stay-hidden"),
    ],
)
def test_mask_token_shows_the_last_four_only_when_enough_stays_hidden(token, shown):
    assert auth.mask_token(token) == shown
