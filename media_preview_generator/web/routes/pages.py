"""Page routes for the web interface (main blueprint)."""

from urllib.parse import urlencode

from flask import redirect, render_template, request, url_for
from loguru import logger

from ...jobs import routing
from ..auth import (
    choose_first_token,
    end_session,
    is_authenticated,
    login_required,
    needs_first_token,
    proxy_logout_url,
    signed_in_by_proxy,
    start_signed_in_session,
    token_typed_twice,
    validate_token,
)
from . import main
from ._helpers import limit_failed_sign_ins, note_failed_sign_in


def _redirect_with_query(endpoint: str, params: list[tuple[str, str]], anchor: str = ""):
    """Redirect an old page address to ``endpoint``, carrying the link's query.

    The query is encoded here, not passed to url_for: a key such as ``_external``, ``_anchor`` or ``endpoint`` would
    steer url_for itself.
    """
    target = url_for(endpoint)
    if params:
        target += f"?{urlencode(params)}"
    if anchor:
        target += f"#{anchor}"
    return redirect(target, code=302)


@main.route("/")
@login_required
def index():
    """Dashboard page. Redirects to setup wizard if setup is incomplete."""
    from ..settings_manager import get_settings_manager

    if not get_settings_manager().is_setup_complete():
        return redirect(url_for("main.setup_wizard"))
    return render_template("index.html", star_card_files=_star_card_files())


def _star_card_files() -> int | None:
    """The number on the Dashboard's star card (whole thousands), or None when the card isn't shown."""
    from ..jobs import get_job_manager
    from ..settings_manager import get_settings_manager

    try:
        if get_settings_manager().get("star_card_answered") is True:
            return None
        thousands = get_job_manager().generated_preview_count() // 1000
    except Exception as exc:
        logger.warning(
            "Couldn't count the files with new previews: {}: {}. The Dashboard's GitHub star card is hidden.",
            type(exc).__name__,
            exc,
        )
        return None
    return thousands * 1000 or None


@main.route("/login", methods=["GET", "POST"])
@limit_failed_sign_ins("5 per minute")
def login():
    """Sign-in page."""
    if request.method == "POST":
        token = request.form.get("token", "")
        if validate_token(token):
            start_signed_in_session()
            logger.info("User signed in successfully")
            return redirect(url_for("main.index"))
        note_failed_sign_in()
        return render_template("login.html", error="Invalid access token")

    if is_authenticated():
        return redirect(url_for("main.index"))
    if needs_first_token():
        return redirect(url_for("main.choose_token"))
    return render_template("login.html")


@main.route("/choose-token", methods=["GET", "POST"])
def choose_token():
    """The first page of a new install: its first visitor chooses the access token and is signed in with it.

    Once a token is chosen this is a way to the sign-in page, so nobody else can choose another one here.
    """
    if not needs_first_token():
        return redirect(url_for("main.login"))
    if request.method == "GET":
        return render_template("choose_token.html")
    token = token_typed_twice(request.form.get("token", ""), request.form.get("confirm_token", ""))
    if token is None:
        return render_template("choose_token.html", error="The two access tokens don't match. Type them again."), 400
    saved = choose_first_token(token)
    if not saved["success"]:
        return render_template("choose_token.html", error=saved["error"]), 400
    start_signed_in_session()
    return redirect(url_for("main.setup_wizard"))


@main.route("/logout", methods=["GET", "POST"])
def logout():
    """Sign out on a POST from the nav's Logout button (it carries the page's CSRF token).

    A GET only asks: any page could make the browser fetch /logout (an ``<img>`` on another app on this host would do),
    so a GET that signed out would let it sign the user out.

    When the proxy or VPN signs the user in, clearing the session alone signs nobody out: the POST opens the proxy's
    sign-out page (AUTH_PROXY_LOGOUT_URL) when one is set, or says to sign out there.
    """
    if request.method == "POST":
        by_proxy = signed_in_by_proxy()
        end_session()
        if not by_proxy:
            return redirect(url_for("main.login"))
        if proxy_logout_url():
            return redirect(proxy_logout_url())
        # The proxy still signs this browser in, so /login would bounce straight back to the Dashboard.
        return render_template("logout.html", signed_in_by_proxy=True, signed_out=True)
    if not is_authenticated():
        return redirect(url_for("main.login"))
    return render_template(
        "logout.html", signed_in_by_proxy=signed_in_by_proxy(), opens_proxy_logout=bool(proxy_logout_url())
    )


@main.route("/settings")
@login_required
def settings():
    """Settings page; its Routing rules section lists each rule in ``jobs.routing.RULES``."""
    return render_template("settings.html", routing_rules=routing.RULES)


@main.route("/logs")
@login_required
def logs_page():
    """Live logs viewer page."""
    return render_template("logs.html")


@main.route("/webhook-activity")
@login_required
def webhook_activity_page():
    """Read-only webhook activity history.

    Relocated from the Automation page so Tools owns the diagnostic /
    history surfaces (Logs, Preview Inspector, Webhook activity) while
    Automation stays focused on configuration (Triggers, Schedules,
    Quiet Hours). The Automation page links here.
    """
    return render_template("webhook_activity.html")


@main.route("/automation")
@login_required
def automation_page():
    """Automation page — unified Triggers (webhooks) + Schedules tabs."""
    return render_template("automation.html")


@main.route("/webhooks")
@login_required
def webhooks_page():
    """Legacy /webhooks route — redirects to the Triggers tab on /automation.

    Kept so existing bookmarks, shared links, and any internal
    `url_for('main.webhooks_page')` calls keep resolving.
    """
    return _redirect_with_query("main.automation_page", list(request.args.items(multi=True)), anchor="webhooks")


@main.route("/schedules")
@login_required
def schedules_page():
    """Legacy /schedules route — redirects to the Schedules tab on /automation.

    Preserves the query string so `?editSchedule=<id>` deep links still fire
    the edit modal on the new page.
    """
    params = list(request.args.items(multi=True))
    if "tab" not in request.args:
        params.append(("tab", "schedules"))
    return _redirect_with_query("main.automation_page", params, anchor="schedules")


@main.route("/inspector")
@login_required
def inspector():
    """Inspector: find a film or episode, then see its preview frames and its intro and credits on one page.

    ``?path=<local media path>`` opens that file; ``?q=`` starts a search; ``?bif=`` opens a bare preview file.
    """
    return render_template("inspector.html")


@main.route("/library-health")
@login_required
def library_health():
    """Library Health: what's done and what's left in each library, per server, from the last check."""
    return render_template("library_health.html")


@main.route("/bif-viewer")
@login_required
def bif_viewer():
    """The old Preview Inspector address: the Inspector, with the link's query kept (``?file=``, ``?bif=``).

    ``?tab=markers`` (the old Intro & Credits entry) has nothing to choose any more and is dropped.
    """
    params = [(k, v) for k, v in request.args.items(multi=True) if k != "tab"]
    return _redirect_with_query("main.inspector", params)


@main.route("/servers")
@login_required
def servers_page():
    """Multi-media-server management page.

    Renders a list of configured Plex / Emby / Jellyfin servers with
    add / edit / delete controls and a per-server connection status.
    The page itself is dumb HTML — all data + auth flows go through
    the ``/api/servers/*`` REST endpoints surfaced by ``api_servers.py``
    and ``api_server_auth.py``.
    """
    return render_template("servers.html")


@main.route("/nodes")
@login_required
def nodes_page():
    """Remote nodes page: other machines that lend this app their GPU/CPU or open Plex's database.

    Dumb HTML like the Servers page; the list, the Add node flow and each node's detail all go through the
    ``/api/nodes*`` REST endpoints (``api_nodes.py``).
    """
    return render_template("nodes.html")


@main.route("/setup")
def setup_wizard():
    """Setup wizard page, for a first run or an unfinished one.

    A finished install goes to the dashboard instead.
    """
    from ..settings_manager import get_settings_manager

    if needs_first_token():
        return redirect(url_for("main.choose_token"))
    if not is_authenticated():
        return redirect(url_for("main.login"))
    if get_settings_manager().is_setup_complete():
        return redirect(url_for("main.index"))

    return render_template("setup.html")
