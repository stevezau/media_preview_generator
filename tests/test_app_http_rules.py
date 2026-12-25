"""What ``create_app`` adds to every request: JSON errors under /api, the redirect to setup, headers, upload caps."""

import io

import pytest

SHARED_FLASK_APP = "api_token"

_TOKEN = {"X-Auth-Token": "test-token-12345678"}
_ONE_MIB = 1024 * 1024


@pytest.fixture
def signed_in(client):
    with client.session_transaction() as sess:
        sess["authenticated"] = True
    return client


class TestApiErrorsAreJson:
    """docs/reference.md, Error responses: every error under /api is a JSON object with an ``error`` message."""

    @pytest.mark.parametrize(
        ("method", "url", "request_args", "status", "said"),
        [
            pytest.param("GET", "/api/no-such-address", {}, 404, "not found", id="unknown-address"),
            pytest.param("DELETE", "/api/health", {}, 405, "not allowed", id="wrong-method"),
            pytest.param(
                "POST",
                "/api/webhooks/incoming",
                {"data": b"x" * (_ONE_MIB + 1), "content_type": "application/x-www-form-urlencoded"},
                413,
                "exceeds the capacity",
                id="body-too-large",
            ),
        ],
    )
    def test_the_frameworks_own_answers(self, client, method, url, request_args, status, said):
        resp = client.open(url, method=method, headers=_TOKEN, **request_args)

        assert (resp.status_code, resp.mimetype) == (status, "application/json")
        assert said in resp.get_json()["error"]
        if status == 405:
            assert "GET" in resp.headers["Allow"]

    def test_a_rate_limited_call_says_the_limit(self, client):
        answers = [client.post("/api/auth/login", json={"token": "wrong-token-value"}) for _ in range(11)]

        assert {resp.status_code for resp in answers[:10]} == {401}
        assert (answers[10].status_code, answers[10].mimetype) == (429, "application/json")
        assert answers[10].get_json() == {"error": "Too many requests: the limit is 10 per 1 minute. Try again later."}

    def test_a_crash_hides_its_details_and_logs_them(self, flask_app, client, monkeypatch, caplog):
        def crash():
            raise RuntimeError("the database is broken")

        # TESTING makes Flask raise the exception into the test client instead of answering 500.
        monkeypatch.setitem(flask_app.config, "PROPAGATE_EXCEPTIONS", False)
        monkeypatch.setitem(flask_app.view_functions, "api.health_check", crash)

        resp = client.get("/api/health")

        assert resp.status_code == 500
        assert resp.get_json() == {"error": "This app hit an internal error. Its log has the details."}
        assert "RuntimeError: the database is broken" in caplog.text

    def test_a_page_keeps_the_html_answer(self, client):
        resp = client.get("/no-such-page")

        assert (resp.status_code, resp.mimetype) == (404, "text/html")

    def test_the_sign_in_page_shows_its_own_rate_limit_message(self, client):
        for _ in range(6):
            resp = client.post("/login", data={"token": "wrong-token-value"})

        assert (resp.status_code, resp.mimetype) == (429, "text/html")
        assert "Too many" in resp.get_data(as_text=True)


class TestRedirectToSetup:
    """Until a server is saved, a signed-in browser is sent to the setup wizard from a page, never from the API."""

    def test_no_api_address_redirects(self, flask_app, signed_in, monkeypatch):
        urls = flask_app.url_map.bind("localhost")
        api_rules = [rule for rule in flask_app.url_map.iter_rules() if rule.rule.startswith("/api/")]
        assert len(api_rules) > 100, "the walk covers the real routes"
        for endpoint in {rule.endpoint for rule in api_rules}:
            # Only what runs before the route is under test; the route itself might start a job or call a server.
            monkeypatch.setitem(flask_app.view_functions, endpoint, lambda **kwargs: ("", 204))

        answers = {}
        for rule in api_rules:
            for method in rule.methods - {"HEAD", "OPTIONS"}:
                # "1" fits every kind of URL variable: text, path and number.
                url = urls.build(rule.endpoint, dict.fromkeys(rule.arguments, 1), method=method)
                answers[f"{method} {url}"] = signed_in.open(url, method=method).status_code

        assert {call: status for call, status in answers.items() if status != 204} == {}

    @pytest.mark.parametrize(
        "page", ["/", "/settings", "/logs", "/servers", "/automation", "/inspector", "/library-health", "/nodes"]
    )
    def test_a_page_redirects(self, signed_in, page):
        resp = signed_in.get(page)

        assert (resp.status_code, resp.headers["Location"]) == (302, "/setup")

    @pytest.mark.parametrize("page", ["/setup", "/logout", "/static/css/style.css"])
    def test_what_setup_itself_needs_does_not(self, signed_in, page):
        assert signed_in.get(page).status_code == 200

    def test_a_signed_out_browser_signs_in_first(self, client):
        resp = client.get("/settings")

        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]

    def test_a_page_opens_once_setup_is_done(self, signed_in):
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set("setup_complete", True)

        assert signed_in.get("/settings").status_code == 200


class TestSecurityHeaders:
    @pytest.mark.parametrize("url", ["/login", "/api/health", "/api/no-such-address"])
    def test_every_answer_carries_them(self, client, url):
        headers = client.get(url).headers

        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["X-Frame-Options"] == "DENY"
        assert headers["Referrer-Policy"] == "strict-origin-when-cross-origin"


class TestSessionCookie:
    @pytest.mark.parametrize(("https", "secure"), [("true", True), ("false", False), (None, False)])
    def test_https_decides_the_secure_flag(self, tmp_path, mock_auth_config, monkeypatch, https, secure):
        from media_preview_generator.web.app import create_app

        monkeypatch.setenv("WEB_AUTH_TOKEN", "test-token-12345678")
        if https is None:
            monkeypatch.delenv("HTTPS", raising=False)
        else:
            monkeypatch.setenv("HTTPS", https)
        app = create_app(config_dir=str(tmp_path))
        app.config["TESTING"] = True

        cookie = app.test_client().get("/login").headers["Set-Cookie"]

        attributes = {part.strip() for part in cookie.split(";")[1:]}
        assert ("Secure" in attributes) is secure
        assert {"HttpOnly", "SameSite=Lax"} <= attributes


class TestFullBackupUploadCap:
    """Only a signed-in browser may send more than 1 MiB, and only to the restore address."""

    @staticmethod
    def _send(client):
        return client.post(
            "/api/settings/full-backup/restore",
            data={"backup": (io.BytesIO(b"x" * (2 * _ONE_MIB)), "backup.zip")},
            content_type="multipart/form-data",
        )

    def test_a_signed_out_upload_is_cut_off(self, flask_app, client):
        # With the higher cap the whole body is read and the CSRF check answers 400, so the status is the proof.
        flask_app.config["WTF_CSRF_ENABLED"] = True

        assert self._send(client).status_code == 413

    def test_a_signed_in_upload_reaches_the_route(self, signed_in):
        resp = self._send(signed_in)

        assert resp.status_code == 400
        assert "isn't a zip file" in resp.get_json()["error"]
