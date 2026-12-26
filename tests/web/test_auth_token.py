"""Token storage in ``web.auth``."""

from __future__ import annotations


class TestAuthTokenFunctions:
    """Token storage in ``web.auth``: env control, length and same-as-current rules, masking."""

    def test_is_token_env_controlled_follows_the_env_var(self, mock_auth_config, monkeypatch):
        from media_preview_generator.web.auth import is_token_env_controlled

        monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
        assert is_token_env_controlled() is False
        monkeypatch.setenv("WEB_AUTH_TOKEN", "env-token-value")
        assert is_token_env_controlled() is True

    def test_set_auth_token_success(self, mock_auth_config, monkeypatch):
        monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
        from media_preview_generator.web.auth import get_auth_token, set_auth_token

        result = set_auth_token("my-new-secure-token")

        assert result["success"] is True
        assert get_auth_token() == "my-new-secure-token"

    def test_set_auth_token_too_short(self, mock_auth_config, monkeypatch):
        monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
        from media_preview_generator.web.auth import set_auth_token

        result = set_auth_token("short")

        assert result["success"] is False
        assert "at least 8 characters" in result["error"]

    def test_set_auth_token_env_locked(self, mock_auth_config, monkeypatch):
        monkeypatch.setenv("WEB_AUTH_TOKEN", "env-controlled-token")
        from media_preview_generator.web.auth import set_auth_token

        result = set_auth_token("my-new-token-123")

        assert result["success"] is False
        assert "environment variable" in result["error"]

    def test_set_auth_token_rejects_same_as_current(self, mock_auth_config, monkeypatch):
        """Setup wizard step 5 forces a new token away from the one printed in the Docker logs."""
        monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
        from media_preview_generator.web.auth import get_auth_token, set_auth_token

        result = set_auth_token(get_auth_token())

        assert result["success"] is False
        assert "different from the current" in result["error"]

    def test_get_token_info_masks_the_config_token(self, mock_auth_config, monkeypatch):
        monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
        from media_preview_generator.web.auth import get_auth_token, get_token_info

        info = get_token_info()

        assert info["env_controlled"] is False
        assert info["source"] == "config"
        token = get_auth_token()
        assert info["token"] == "****" + token[-4:]
        assert info["token_length"] == len(token)

    def test_get_token_info_env_source_shows_only_the_last_four(self, mock_auth_config, monkeypatch):
        monkeypatch.setenv("WEB_AUTH_TOKEN", "env-token-12345")
        from media_preview_generator.web.auth import get_token_info

        info = get_token_info()

        assert info["env_controlled"] is True
        assert info["source"] == "environment"
        assert info["token"] == "****2345"
