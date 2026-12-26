"""Setup Health rows for Intro & Credits.

Every row is built from the facts the server Edit tab already computed — the capability report behind
``GET /api/markers/servers/<id>/status`` — so the two surfaces can never disagree, and a server with Intro &
Credits switched off is never contacted for them.

Two things ``web/static/js/servers.js`` requires of these rows:

* ``severity`` is never ``"info"``: ``splitChecks`` drops an info row on purpose, so an info row would
  simply never render. A row with nothing to fix is ``"recommended"`` with ``ok: True`` and lands in "All good".
* The Jellyfin and Emby plugin rows live in a section whose ``id`` is ``"plugin"``, whose first check's
  ``current`` is ``"not installed"`` or a version string — the install controls read exactly that.

A fact the capability check never reached is unknown, and an unknown fact emits no row: ``capability()`` stops at
the first problem it finds, so a Plex whose database is on another machine says nothing about Plex Pass.

The one exception is each Plex library's own "Intro markers" / "Credits markers" setting: the Edit tab doesn't show
it, so :func:`marker_facts` reads it itself whenever Plex answered the capability check. While one is off, Plex hides
every skip marker of that type in the library, ours included, so an off setting is a must-fix row.
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field, replace
from typing import Any

from ..plex_db.errors import Capability
from ..servers.base import ServerConfig, ServerType
from ..utils import log_swallowed
from .publishers.base import SERVER_MARKERS_OFF

SECTION_ID = "markers"
SECTION_TITLE = "Intro & Credits"
PLUGIN_SECTION_ID = "plugin"
CRITICAL = "critical"
RECOMMENDED = "recommended"

OFF_REASON = "Nothing here is checked until you switch it on."
OFF_TOOLTIP = "Turn it on in the Intro & Credits tab to send intro and credits markers to this server."

UNCHECKED_LABEL = "Couldn't check Intro & Credits"
UNCHECKED_TOOLTIP = "The check for this server didn't finish."

PASS_LABEL = "Skip buttons need Plex Pass"
PASS_LABEL_OK = "Plex Pass is active"
PASS_REASON = "Nothing is written until the server has Plex Pass."
PASS_TOOLTIP = "Plex only shows Skip Intro and Skip Credits to viewers on a server with Plex Pass."

TAG_ROW_LABEL = "Plex hasn't made its marker list yet"
TAG_ROW_LABEL_OK = "Plex's marker list is ready"
TAG_ROW_REASON = "Turn on Plex's own intro detection for one library and play a file, then check again."
TAG_ROW_TOOLTIP = "Plex builds this list the first time it finds a marker itself. This app never creates it."

LOCAL_DB_LABEL = "Plex's library database isn't on this machine"
LOCAL_DB_LABEL_OK = "Plex's library database is on this machine"
LOCAL_DB_REASON = "Add a Plex database node on the Plex machine, or run this app on the same machine as Plex."
LOCAL_DB_TOOLTIP = (
    "Markers go straight into Plex's database, so this app must run on the Plex machine, or reach it through a Plex "
    "database node."
)
# With a Plex database node the check ran on ITS machine, so the row can't say "this machine" — the app is already
# where it belongs, and the advice above would tell the user to move the one thing the node exists to avoid moving.
LOCAL_DB_LABEL_AGENT = "The Plex database node isn't on the machine with Plex's database"
LOCAL_DB_LABEL_AGENT_OK = "The Plex database node is on the machine with Plex's database"
LOCAL_DB_REASON_AGENT = "Run the Plex database node on the Plex machine, with Plex's config folder on a local disk."
LOCAL_DB_CURRENT_AGENT = "the node's machine"
LOCAL_DB_TOOLTIP_AGENT = (
    "Markers go straight into Plex's database, so the Plex database node must run on the Plex machine with that "
    "machine's own copy of Plex's config folder."
)
LOCAL_DB_TODO = "<p>Run this app on the Plex machine, or add a Plex database node beside Plex. Everything else about this server keeps working.</p>"
LOCAL_DB_TODO_AGENT = (
    "<p>The Plex database node does this write, so this app can stay where it is. Run the node on the Plex "
    "machine with Plex's config folder on one of that machine's own disks (in Docker, mount it from one). Everything else about this server keeps working.</p>"
)

# Any other refusal by the capability check (the database not found or not writable, a layout this app doesn't know,
# Plex not answering): the check's own message is the reason, since no other row explains it.
DB_REFUSED_LABEL = "Plex's database can't take markers"
DB_REFUSED_REASON = "Markers aren't written until this is fixed. The Intro & Credits tab says why."
DB_REFUSED_TOOLTIP = "Markers go straight into Plex's database. This is what the check found when it tried it."
DB_REFUSED_EXPLANATION = (
    "<p>Every Intro &amp; Credits file is skipped, and nothing reaches Plex, until its library database can be "
    "found and written and this app knows its layout.</p>"
)

AGENT_LABEL_OK = "The Plex database node is connected"
AGENT_RECOMMENDED = "connected"
AGENT_TOOLTIP = (
    "A Plex on another machine is written by the Plex database node running beside it; without it, no marker "
    "reaches this server."
)
# Connection state (``publishers.plex_remote.AGENT_*``) → this row's label, ``current`` and reason. An unknown state
# reads as "can't be reached", the same fallback the Edit tab's badge uses (``markers_server_tab.js AGENT_BADGES``).
AGENT_STATES: dict[str, tuple[str, str, str]] = {
    "unreachable": (
        "The Plex database node isn't answering",
        "can't be reached",
        "Markers wait here until it answers again. Nothing is lost.",
    ),
    "rejected": (
        "The Plex database node refused this app's key",
        "key refused",
        "Set the same key on the node and on the Nodes page.",
    ),
    "incompatible": (
        "The Plex database node and this app are different versions",
        "version mismatch",
        "The Intro & Credits tab says which of the two to update.",
    ),
    "no_role": (
        "The chosen node doesn't have its Plex database role turned on",
        "role off",
        "Start that node with the Plex database role (NODE_ROLES=worker,plex_db), or choose another node in "
        "Edit → Connection.",
    ),
    # This app refused to send anything (``plex_remote.node_refusal``).
    "disabled": (
        "The Plex database node is turned off",
        "turned off",
        "Turn it back on in the Nodes page, then run Intro & Credits again: nothing is written to Plex while it is off.",
    ),
    "no_node": (
        "This server's Plex database node isn't on the Nodes page",
        "no node",
        "Choose a Plex database node in Edit → Connection.",
    ),
    "unconfirmed_node": (
        "The Plex database node reports a new id",
        "not confirmed",
        "Type the node's key again on its Settings tab on the Nodes page to confirm it is the same Plex.",
    ),
}
AGENT_FALLBACK_STATE = "unreachable"
# States where this app refused to send anything: the fix is in this app (the Nodes page, Edit → Connection), not on
# the node's machine.
AGENT_FIXED_IN_APP = frozenset({"disabled", "no_node", "unconfirmed_node"})
# Connected, and refused anyway: the node is beside a different Plex than this server (a mistyped address).
AGENT_WRONG_PLEX = (
    "The Plex database node is beside a different Plex",
    "wrong Plex server",
    "Check which node this server uses in Edit → Connection: markers would have gone into the wrong database.",
)
AGENT_EXPLANATION = (
    "<p>Plex has no API for intro and credits markers, so they are written into its database, which only works "
    "from the machine that database is on. When Plex is on another machine, the Plex database node is the only way "
    "in. While it isn't answering, no marker reaches this server. The next Intro &amp; Credits job sends them "
    "once it answers.</p>"
)

# Plex's names for its settings: each library's own (Edit library → Advanced) and the server-wide ones (Settings →
# Library).
LIBRARY_SETTING_NAMES = {"intro": "Intro markers", "credits": "Credits markers"}
SERVER_SETTING_NAMES = {"intro": "Generate intro video markers", "credits": "Generate credits video markers"}
_DETECTING = {"intro": "intros", "credits": "credits"}

# A library whose own "Intro markers" / "Credits markers" setting is off: Plex serves no marker of that type there.
HIDDEN_LABEL = "{library}: skip buttons are hidden"
HIDDEN_LABEL_OK = "Plex shows skip buttons in your Intro & Credits libraries"
HIDDEN_REASON_BOTH = (
    'Plex\'s "Intro markers" and "Credits markers" are off for this library, and Plex then hides every skip marker in '
    "it, this app's included."
)
HIDDEN_REASON_ONE = (
    "Plex's \"{setting}\" is off for this library, and Plex then hides every {kind} marker in it, this app's included."
)
HIDDEN_TOOLTIP = (
    "While a library's own Intro markers or Credits markers setting is off, Plex shows no skip buttons there."
)
HIDDEN_TURN_ON = "Turn on"
HIDDEN_EXPLANATION = (
    "<p>While a library's own <em>Intro markers</em> or <em>Credits markers</em> setting is off (Plex: Edit library "
    "→ Advanced), Plex serves no marker of that type there, so nobody sees Skip Intro or Skip Credits, even though "
    "the markers are in Plex's database. Only TV libraries have the intro setting. <strong>Turn on</strong> switches "
    "the setting back on for the types listed.</p>"
    "<p>If you turned it off to stop Plex detecting, set Plex's server-wide <em>Generate intro video markers</em> "
    "and <em>Generate credits video markers</em> (Plex settings → Library) to Never instead. That stops Plex's own "
    "detection in every library and keeps skip buttons working.</p>"
)
# The note under the last hidden library: the server-wide switch that does what turning a library's setting off was for.
NEVER_NOTE_BOTH = (
    "Don't want Plex detecting intros itself? Set Plex's server-wide \"Generate intro video markers\" and "
    '"Generate credits video markers" to Never instead. That stops Plex\'s detection and keeps skip buttons working.'
)
NEVER_NOTE_ONE = (
    "Don't want Plex detecting {detecting} itself? Set Plex's server-wide \"{setting}\" to Never instead. That stops "
    "Plex's detection and keeps skip buttons working."
)
NEVER_BUTTON = "Set server-wide to Never"
NEVER_TOOLTIP = (
    "Plex settings → Library → Generate intro / credits video markers → Never. Stops Plex's own detection in every "
    "library; every library keeps its skip buttons."
)

DETECTION_LABEL = "Plex's own detection can replace your markers"
DETECTION_LABEL_OK = "Plex's own detection is off"
DETECTION_LABEL_OK_LIBRARIES = "Plex's own detection doesn't reach your Intro & Credits libraries"
DETECTION_LABEL_KEEP = "Keeping Plex's own markers: its detection can stay on"
DETECTION_REASON = "Plex settings → Library → Generate intro and credits video markers → Never."
DETECTION_TOOLTIP = (
    "Plex finds markers itself only in libraries where its server setting and the library's own setting are both on."
)
DETECTION_EXPLANATION = (
    "<p>When Plex analyses a file again, its own detection replaces every marker on it, this app's included. The next "
    "Intro &amp; Credits job puts this app's back, but the file shows Plex's times until then. This check looks at Plex's "
    "server-wide <em>Generate intro video markers</em> and <em>Generate credits video markers</em> settings (Plex "
    "settings → Library). Only TV libraries have intro detection.</p>"
    "<p><strong>Set server-wide to Never</strong> stops Plex's detection in every library and keeps skip buttons "
    "working. Don't turn a library's own <em>Intro markers</em> or <em>Credits markers</em> setting off instead, "
    "because Plex then shows no skip buttons in that library.</p>"
    '<p>To keep Plex\'s markers, choose "Keep Plex\'s" under "When Plex has its own markers" in the Intro '
    "&amp; Credits tab. This row then has nothing to warn about.</p>"
)

PLUGIN_MISSING_REASON = "Without it, nothing can send markers to this server."
JELLYFIN_PLUGIN_TOOLTIP = (
    "Jellyfin takes intro and credits markers only through this plugin. Installing it restarts Jellyfin."
)
EMBY_PLUGIN_LABEL = "Media Preview Bridge for Emby plugin"
EMBY_PLUGIN_TOOLTIP = "Emby takes intro and credits markers only through this plugin."
EMBY_MANUAL_REASON = (
    "This Emby's plugin catalog doesn't list it. Install it by hand. The guide is in the Intro & Credits tab."
)
# The Edit tab makes no claim about the catalogue it couldn't read (``markers_server_tab.js``), and neither
# does this row: it offers no button either way, but it doesn't say Emby hasn't got the plugin listed.
EMBY_CATALOG_UNREAD_REASON = (
    "Couldn't read this Emby's plugin catalog. Install it by hand. The guide is in the Intro & Credits tab."
)

OUTDATED_LABEL = "The plugin is too old for intro and credits markers"
OUTDATED_REASON = "Previews still work. Markers wait until it's updated."
OUTDATED_TOOLTIP = (
    "This version of the plugin can't take intro and credits markers. Updating installs the newest version."
)
# No version number is known to recommend: "outdated" means the installed build doesn't answer the markers
# feature, not that it is older than a number this app carries.
NEWEST = "newest"

_UNKNOWN_STATE = "unknown"


@dataclass(frozen=True)
class MarkerFacts:
    """What the Edit tab's capability check knows about one server's Intro & Credits setup.

    Attributes:
        enabled: Whether Intro & Credits is switched on for this server; ``None`` when that couldn't be read.
        state: The :class:`~media_preview_generator.plex_db.errors.Capability` value the check
            returned, or ``"unknown"``.
        details: That report's ``details`` — the facts the rows below are read from.
        message: That report's message, for a refusal no other row explains.
        keep_plex: Whether this Plex server is set to "Keep Plex's" (``on_plex_redetect``).
        libraries: ``(id, name)`` of each library in this server's Intro & Credits selection, in order.
        library_detection: Each library's own "Intro markers" / "Credits markers" settings, as
            :meth:`~media_preview_generator.servers.plex.PlexServer.get_library_marker_detection` returns them;
            None when they weren't read or couldn't be.
        check_failed: Why the check itself failed, "" when it ran (then :func:`unchecked_section` is the answer).
    """

    enabled: bool | None
    state: str = _UNKNOWN_STATE
    details: dict[str, Any] = field(default_factory=dict)
    message: str = ""
    keep_plex: bool = False
    libraries: tuple[tuple[str, str], ...] = ()
    library_detection: dict[str, dict[str, Any]] | None = None
    check_failed: str = ""

    @property
    def on(self) -> bool:
        """Whether Intro & Credits is switched on for this server."""
        return self.enabled is True

    @property
    def plex_pass(self) -> bool | None:
        """Whether this Plex server has Plex Pass; None when it couldn't be read."""
        value = self.details.get("plex_pass")
        return value if isinstance(value, bool) else None

    @property
    def agent(self) -> dict[str, Any] | None:
        """The Plex database node's block from the capability details; None when no node did the check.

        Its presence is what switches this server's Plex rows to the node's wording, exactly as it does on the
        Edit tab (``markers_server_tab.js agentDetails``).
        """
        value = self.details.get("agent")
        return value if isinstance(value, dict) else None

    @property
    def agent_state(self) -> str | None:
        """The node's connection state, or None when no node did the check.

        ``""`` for a node block that doesn't say — read as :data:`AGENT_FALLBACK_STATE` where it is used.
        """
        agent = self.agent
        return None if agent is None else str(agent.get("state") or "")

    @property
    def agent_refused(self) -> bool:
        """Whether the capability check stopped at the node, so nothing past it was read at all."""
        return self.state == Capability.AGENT_UNAVAILABLE.value

    @property
    def db_on_this_machine(self) -> bool | None:
        """Whether Plex's database is the file this app can write; None when the check never got that far.

        ``lock_holder`` True is Plex holding this very file open, which is the only proof of "same machine"
        there is; ``needs_local_db`` is the refusal, whether for a network share or for a second copy of the
        file under a different path.
        """
        if self.state == Capability.NEEDS_LOCAL_DB.value:
            return False
        return True if self.details.get("lock_holder") is True else None

    @property
    def marker_list_present(self) -> bool | None:
        """Whether Plex's ``tag_type=12`` marker row exists; None when the check never got that far.

        The tag row is the last thing ``capability()`` reads, so only a READY server proves it is there.
        """
        if self.state == Capability.NEEDS_PLEX_DETECTION_ONCE.value:
            return False
        return True if self.state == Capability.READY.value else None

    @property
    def plex_detection_on(self) -> bool | None:
        """Whether Plex's own intro/credits detection is on; None when the prefs couldn't be read.

        Same rule as the Edit tab's ``plexDetectionOn`` (``markers_server_tab.js``): any pref that answered
        something other than ``never`` counts as on.
        """
        detection = self.details.get("detection")
        if not isinstance(detection, dict):
            return None
        values = [detection.get("intro"), detection.get("credits")]
        if all(value is None for value in values):
            return None
        return any(value is not None and value != "never" for value in values)

    @property
    def plex_detects(self) -> tuple[str, ...]:
        """The types Plex's server-wide prefs let it detect: answered, and not ``never``."""
        detection = self.details.get("detection")
        if not isinstance(detection, dict):
            return ()
        return tuple(kind for kind in ("intro", "credits") if detection.get(kind) not in (None, "never"))

    def detected_types(self) -> tuple[str, ...] | None:
        """The types Plex's own detection reaches in the Intro & Credits libraries.

        A type counts where the server-wide pref lets Plex detect it and a selected library has it (intro only in TV
        libraries), whatever that library's own setting says: an off one is a must-fix row
        (:func:`library_marker_checks`), and Plex detects there again once it is turned back on.

        Returns:
            Those types, in :attr:`plex_detects` order; None when the libraries' kinds couldn't be read.
        """
        types = self.plex_detects
        if not types or not self.libraries:
            return ()
        if self.library_detection is None:
            return None
        kinds = {
            entry.get("type")
            for library_id, _name in self.libraries
            if (entry := self.library_detection.get(library_id)) is not None
        }
        reachable = {"intro": "show" in kinds, "credits": bool(kinds)}
        return tuple(kind for kind in types if reachable[kind])

    @property
    def plugin_installed(self) -> bool | None:
        """Whether the Bridge plugin is installed; None when the check couldn't tell."""
        if self.state == Capability.NEEDS_PLUGIN.value:
            return False
        if self.state in (Capability.PLUGIN_OUTDATED.value, Capability.READY.value):
            return True
        return None

    @property
    def plugin_takes_markers(self) -> bool | None:
        """Whether the installed plugin answers the markers feature; None when the check couldn't tell."""
        if self.state == Capability.PLUGIN_OUTDATED.value:
            return False
        return True if self.state == Capability.READY.value else None

    @property
    def plugin_version(self) -> str:
        """The installed plugin's version, or ``""`` when it isn't known."""
        return str(self.details.get("plugin_version") or "")

    @property
    def catalog_listed(self) -> bool | None:
        """Whether Emby's own plugin catalogue offers the plugin; None when the catalogue couldn't be read."""
        value = self.details.get("catalog_listed")
        return value if isinstance(value, bool) else None


def marker_facts(server: Any, config: ServerConfig | None) -> MarkerFacts:
    """This server's Intro & Credits facts, from the payload the Edit tab already asks for.

    Nothing is contacted when the feature is off for this server: the switch is read from the stored settings
    first, so a user who never turned Intro & Credits on pays no probe for these rows. The one exception is
    Plex's per-library "Intro markers" / "Credits markers" settings, read fresh below (never a second probe
    otherwise) so the rows reflect a setting flipped after the Edit tab last asked.

    Args:
        server: Live client for ``config``.
        config: The server's config; ``None`` for a client built from the legacy single-server Config.

    Returns:
        The facts. ``enabled`` is ``None`` when the settings or the status payload couldn't be read; ``check_failed``
        then says so, and also when the capability check itself failed.
    """
    if config is None:
        return MarkerFacts(enabled=None)
    # ``load_server`` is the one reader of the stored block everywhere else too, so a block it refuses (a Plex
    # switched on without the database-write confirmation) reads as off here exactly as it does to the job
    # that would publish. The Edit tab is where the refusal itself is explained.
    from .settings import load_server

    try:
        settings = load_server(config.markers, config.type.value)
    except Exception as exc:
        log_swallowed("WARNING", "Intro & Credits settings for {} unreadable: {!r}", config.name, exc, exc=exc)
        return MarkerFacts(enabled=None, check_failed=f"Couldn't read this server's settings ({type(exc).__name__})")
    if not settings.enabled:
        return MarkerFacts(enabled=False)

    from .inspect import server_status_payload

    try:
        payload = server_status_payload(server, config)
    except Exception as exc:
        log_swallowed("WARNING", "Intro & Credits status for {} failed: {!r}", config.name, exc, exc=exc)
        return MarkerFacts(enabled=None, check_failed=f"Couldn't check this server ({type(exc).__name__})")
    capability = payload.get("capability") or {}
    details = capability.get("details")
    facts = MarkerFacts(
        enabled=bool(payload.get("enabled")),
        state=str(capability.get("state") or _UNKNOWN_STATE),
        details=dict(details) if isinstance(details, dict) else {},
        message=str(capability.get("message") or ""),
    )
    if facts.state == _UNKNOWN_STATE and facts.message:  # the check itself failed (``inspect``)
        facts = replace(facts, check_failed=facts.message)
    if config.type is not ServerType.PLEX:
        return facts
    from .ownership import marker_libraries

    facts = replace(
        facts,
        keep_plex=settings.on_plex_redetect == "keep_plex",
        libraries=tuple((str(lib.id), str(lib.name or lib.id)) for lib in marker_libraries(config)),
    )
    # The one fact the capability check doesn't carry, read fresh so the rows change as soon as a library's setting
    # is turned back on. Whatever Plex's detection does: an off setting hides "Keep Plex's" own markers just the same.
    # Only once Plex answered the check (Plex Pass or its detection prefs): an unreachable Plex isn't asked again.
    plex_answered = facts.plex_pass is not None or facts.plex_detection_on is not None
    if not facts.libraries or not plex_answered:
        return facts
    try:
        library_detection = server.get_library_marker_detection([library_id for library_id, _ in facts.libraries])
    except Exception as exc:
        log_swallowed("DEBUG", "Plex library detection prefs for {} failed: {!r}", config.name, exc, exc=exc)
        library_detection = None
    return replace(facts, library_detection=library_detection if isinstance(library_detection, dict) else None)


def readiness_row(
    check_id: str,
    label: str,
    *,
    severity: str,
    ok: bool,
    tooltip: str,
    explanation: str,
    current: Any = None,
    recommended: Any = None,
    reason: str | None = None,
    actions: dict[str, Any] | None = None,
    fix_action: str | None = None,
    fix_label: str | None = None,
    fix_where: str | None = None,
    bulk: bool = True,
) -> dict[str, Any]:
    """One check in the envelope ``MediaServer.previews_readiness`` documents.

    ``fix_label`` names the fix button when "Apply recommended" wouldn't say what it does. ``bulk=False`` keeps the
    fix out of "Fix must-fix items" / "Fix all": it is applied only from its own button, after its own confirmation.
    """
    check: dict[str, Any] = {
        "id": check_id,
        "label": label,
        "tooltip": tooltip,
        "explanation": explanation,
        "ok": ok,
        "severity": severity,
        "current": current,
        "recommended": recommended,
        "actions": actions or {},
        "reason": reason,
        "meta": {},
    }
    if fix_action is not None:
        check["fix_action"] = fix_action
    if fix_label is not None:
        check["fix_label"] = fix_label
    if fix_where is not None:
        check["fix_where"] = fix_where
    if not bulk:
        check["bulk"] = False
    return check


def readiness_envelope(
    checks: list[dict[str, Any]],
    *,
    section_id: str = SECTION_ID,
    title: str = SECTION_TITLE,
) -> dict[str, Any]:
    """A section around its rows: ``ok`` when every row is, ``critical`` when a critical row fails."""
    failing_critical = any(c["ok"] is False and c["severity"] == CRITICAL for c in checks)
    return {
        "id": section_id,
        "title": title,
        "ok": all(c["ok"] for c in checks),
        "severity": CRITICAL if failing_critical else RECOMMENDED,
        "checks": checks,
    }


def _section(checks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Wrap Intro & Credits rows in their section; None when there is nothing to say."""
    return readiness_envelope(checks) if checks else None


def off_section() -> dict[str, Any]:
    """The one row a server with Intro & Credits switched off gets.

    Emitted as ``recommended`` + ``ok: True`` so it lands in "All good": an ``info`` row is dropped by
    ``shared_ui.js splitChecks`` and would never render. No ``current``/``recommended`` pair — the label
    already says the state.
    """
    row = readiness_row(
        "markers_off",
        SERVER_MARKERS_OFF,
        severity=RECOMMENDED,
        ok=True,
        tooltip=OFF_TOOLTIP,
        explanation=(
            "<p>This server isn't sent intro and credits markers, so none of the Intro &amp; Credits checks apply. "
            "Turn it on in the Intro &amp; Credits tab of this dialog and the checks for this server "
            "(Plex Pass, the plugin, where Plex's database lives) appear here.</p>"
        ),
        reason=OFF_REASON,
    )
    return readiness_envelope([row])


def unchecked_section(reason: str) -> dict[str, Any]:
    """The one row a server gets when its Intro & Credits check failed: no rows would read as nothing wrong."""
    row = readiness_row(
        "markers_unchecked",
        UNCHECKED_LABEL,
        severity=RECOMMENDED,
        ok=False,
        tooltip=UNCHECKED_TOOLTIP,
        explanation=(
            "<p>The check for this server didn't finish, so this card can't say whether markers can be sent to it. "
            "Open this card again to check once more. The app's log has the details.</p>"
        ),
        reason=reason,
    )
    return readiness_envelope([row])


def agent_check(facts: MarkerFacts) -> dict[str, Any] | None:
    """The Plex database node's row, or None when no node is configured for this server.

    The node is the whole write path for a Plex on another machine, and a refusal by it (``AGENT_UNAVAILABLE``)
    stops the capability check before Plex Pass, the marker list and the database are read. Without this row those
    unknown facts emit nothing, so a Plex writing no markers at all would show either no Intro & Credits section
    or — when Plex itself still answers over HTTP — a lone green "Plex Pass is active".

    Args:
        facts: This server's facts, from :func:`marker_facts`.

    Returns:
        The row, or None when no node answered this check — this server has none, or the check stopped before
        it (Intro & Credits off, or the database write not confirmed yet).
    """
    if facts.agent is None and not facts.agent_refused:
        return None
    agent = facts.agent or {}
    state = facts.agent_state or AGENT_FALLBACK_STATE
    # Connected AND not refused: a node that answered is still refused when it turns out to be beside a
    # different Plex than this server, and that must not read as a passing row.
    ok = state == AGENT_RECOMMENDED and not facts.agent_refused
    if ok:
        label, current, reason = AGENT_LABEL_OK, AGENT_RECOMMENDED, None
    elif agent.get("wrong_plex"):
        # Only ``_another_plexs_node`` sets this. Inferring it from "connected yet refused" would also catch an
        # node whose answer simply couldn't be decoded, and send the user to change a correct address.
        label, current, reason = AGENT_WRONG_PLEX
    else:
        label, current, reason = AGENT_STATES.get(state, AGENT_STATES[AGENT_FALLBACK_STATE])
    return readiness_row(
        "markers_plex_agent",
        label,
        severity=CRITICAL,
        ok=ok,
        tooltip=AGENT_TOOLTIP,
        explanation=AGENT_EXPLANATION,
        current=current,
        recommended=AGENT_RECOMMENDED,
        reason=reason,
        fix_where="app" if state in AGENT_FIXED_IN_APP and not ok else "agent",
    )


def plex_section(facts: MarkerFacts) -> dict[str, Any] | None:
    """The Intro & Credits rows for a Plex server, or None when nothing about markers is known.

    Args:
        facts: This server's facts, from :func:`marker_facts`.

    Returns:
        The section to append to Plex's readiness envelope (:func:`unchecked_section` when the check failed); None
        when Intro & Credits is off (use :func:`off_section`), or when the check established no fact.
    """
    if facts.check_failed:
        return unchecked_section(facts.check_failed)
    if not facts.on:
        return None
    checks: list[dict[str, Any]] = []

    agent_row = agent_check(facts)
    if agent_row is not None:
        checks.append(agent_row)

    has_pass = facts.plex_pass
    if has_pass is not None:
        checks.append(
            readiness_row(
                "markers_plex_pass",
                PASS_LABEL_OK if has_pass else PASS_LABEL,
                severity=CRITICAL,
                ok=has_pass,
                tooltip=PASS_TOOLTIP,
                explanation=(
                    "<p>A Plex server without Plex Pass serves no intro or credits markers, this app's or its own, "
                    "so nobody sees Skip Intro or Skip Credits. This app writes nothing to it until the server "
                    "has a Pass. The account watching also needs Plex Pass, or to be in your Plex Home.</p>"
                ),
                current="active" if has_pass else "not active",
                recommended="active",
                reason=None if has_pass else PASS_REASON,
            )
        )

    tag_row = facts.marker_list_present
    if tag_row is not None:
        checks.append(
            readiness_row(
                "markers_plex_tag_row",
                TAG_ROW_LABEL_OK if tag_row else TAG_ROW_LABEL,
                severity=CRITICAL,
                ok=tag_row,
                tooltip=TAG_ROW_TOOLTIP,
                explanation=(
                    "<p>Plex only serves markers attached to a marker list it made itself, and this app never "
                    "creates one. To get one, turn on Plex's own intro detection for a library, play a file, "
                    "and check again. Afterwards you can set Plex's server-wide detection back to Never. "
                    "Leave the library's own setting on, or Plex hides every skip marker in it.</p>"
                ),
                current="present" if tag_row else "missing",
                recommended="present",
                reason=None if tag_row else TAG_ROW_REASON,
            )
        )

    local_db = facts.db_on_this_machine
    if local_db is not None:
        if facts.agent is not None:
            label = LOCAL_DB_LABEL_AGENT_OK if local_db else LOCAL_DB_LABEL_AGENT
            here, reason, what_to_do = LOCAL_DB_CURRENT_AGENT, LOCAL_DB_REASON_AGENT, LOCAL_DB_TODO_AGENT
            tooltip = LOCAL_DB_TOOLTIP_AGENT
        else:
            label = LOCAL_DB_LABEL_OK if local_db else LOCAL_DB_LABEL
            here, reason, what_to_do = "this machine", LOCAL_DB_REASON, LOCAL_DB_TODO
            tooltip = LOCAL_DB_TOOLTIP
        checks.append(
            readiness_row(
                "markers_plex_db_local",
                label,
                severity=CRITICAL,
                ok=local_db,
                tooltip=tooltip,
                explanation=(
                    "<p>Plex has no API for intro and credits markers, so they are written into its database. "
                    "That is only safe from the machine the database file is on. Over a network share the "
                    "write could corrupt it, so it is refused and Plex's database is left alone.</p>"
                    f"{what_to_do}"
                ),
                current=here if local_db else "another machine",
                recommended=here,
                reason=None if local_db else reason,
                fix_where="agent" if facts.agent is not None else None,
            )
        )

    # A busy database is "can't tell" (asked again on the next run), not a refusal.
    refused = facts.state not in (Capability.READY.value, _UNKNOWN_STATE) and not facts.details.get("db_busy")
    if refused and not any(c["ok"] is False and c["severity"] == CRITICAL for c in checks):
        checks.append(
            readiness_row(
                "markers_plex_db",
                DB_REFUSED_LABEL,
                severity=CRITICAL,
                ok=False,
                tooltip=DB_REFUSED_TOOLTIP,
                explanation=DB_REFUSED_EXPLANATION,
                reason=facts.message or DB_REFUSED_REASON,
                # The database, its folder and the user writing it are set where the check ran.
                fix_where="agent" if facts.agent is not None else "app",
            )
        )

    checks.extend(library_marker_checks(facts))

    detection_row = detection_check(facts)
    if detection_row is not None:
        checks.append(detection_row)

    return _section(checks)


def _setting_names_html(names: dict[str, str], types: tuple[str, ...]) -> str:
    return " and ".join(f"<em>{names[kind]}</em>" for kind in types)


def _turn_on_action(library_name: str, library_id: str, types: tuple[str, ...]) -> dict[str, Any]:
    """The per-library Turn on action: that library's own "Intro markers" / "Credits markers" for ``types``."""
    from ..servers.plex_marker_prefs import LIBRARY_MARKER_DETECTION_PREFS

    settings = _setting_names_html(LIBRARY_SETTING_NAMES, types)
    return {
        "action": "turn_on_plex_library_markers",
        "args": {"library_id": library_id, "prefs": [LIBRARY_MARKER_DETECTION_PREFS[kind] for kind in types]},
        "confirm": {
            "kind": "button",
            "phrase": "",
            # The confirm modal renders this as HTML, so the library's name is escaped.
            "body": (
                f"Turns Plex's {settings} back on in {html.escape(library_name)} only (Edit library → Advanced), so "
                "Plex serves the skip markers there again, this app's included."
            ),
        },
    }


def _never_action(types: tuple[str, ...]) -> dict[str, Any]:
    """Set Plex's server-wide detection of ``types`` to Never: its detection stops, and nothing is hidden."""
    what = " and ".join(_DETECTING[kind] for kind in types)
    settings = _setting_names_html(SERVER_SETTING_NAMES, types)
    return {
        "action": "set_plex_detection_never",
        "args": {"types": list(types)},
        "confirm": {
            "kind": "button",
            "phrase": "",
            "body": (
                f"Sets Plex's server-wide {settings} to Never (Plex settings → Library). Plex stops detecting {what} "
                "itself in every library, and every library keeps its skip buttons, this app's included."
            ),
        },
    }


def _hidden_reason(types: tuple[str, ...]) -> str:
    if len(types) > 1:
        return HIDDEN_REASON_BOTH
    return HIDDEN_REASON_ONE.format(setting=LIBRARY_SETTING_NAMES[types[0]], kind=types[0])


def _never_note(types: tuple[str, ...]) -> dict[str, Any]:
    if len(types) > 1:
        text = NEVER_NOTE_BOTH
    else:
        text = NEVER_NOTE_ONE.format(detecting=_DETECTING[types[0]], setting=SERVER_SETTING_NAMES[types[0]])
    return {"text": text, "tooltip": NEVER_TOOLTIP, "button": NEVER_BUTTON, "action": _never_action(types)}


def library_marker_checks(facts: MarkerFacts) -> list[dict[str, Any]]:
    """One must-fix row per Intro & Credits library with its own "Intro markers" or "Credits markers" setting off.

    Plex serves no marker of that type in such a library, its own or ours, so no skip button shows there: the fix is
    to turn the setting back on, never off. The last row carries a note offering Plex's server-wide Never for the
    types in scope — what a user turning a library's setting off wanted, without hiding anything — unless Plex
    already never detects them or the server keeps Plex's own markers.

    Args:
        facts: This server's facts, from :func:`marker_facts`.

    Returns:
        The rows; one passing row when every selected library's settings are known and on; none when a setting
        couldn't be read (an unknown fact emits no row).
    """
    if facts.library_detection is None:
        return []
    hidden: list[tuple[str, str, tuple[str, ...]]] = []
    seen = False
    all_known = True
    for library_id, name in facts.libraries:
        entry = facts.library_detection.get(library_id)
        if entry is None:
            continue  # not a movie or TV library: nothing to show
        seen = True
        kinds = ("intro", "credits") if entry.get("type") == "show" else ("credits",)
        off = tuple(kind for kind in kinds if entry.get(kind) is False)
        if off:
            hidden.append((library_id, name, off))
        elif any(entry.get(kind) is None for kind in kinds):
            all_known = False
    if not hidden:
        if not seen or not all_known:
            return []
        return [
            readiness_row(
                "markers_plex_library_markers",
                HIDDEN_LABEL_OK,
                severity=CRITICAL,
                ok=True,
                tooltip=HIDDEN_TOOLTIP,
                explanation=HIDDEN_EXPLANATION,
                current="on",
                recommended="on",
            )
        ]
    rows = [
        readiness_row(
            f"markers_plex_library_markers_{library_id}",
            HIDDEN_LABEL.format(library=name),
            severity=CRITICAL,
            ok=False,
            tooltip=HIDDEN_TOOLTIP,
            explanation=HIDDEN_EXPLANATION,
            current="off",
            recommended="on",
            reason=_hidden_reason(off),
            actions={"enable": _turn_on_action(name, library_id, off)},
            fix_action="enable",
            fix_label=HIDDEN_TURN_ON,
        )
        for library_id, name, off in hidden
    ]
    off_anywhere = {kind for _id, _name, off in hidden for kind in off}
    never_types = () if facts.keep_plex else tuple(kind for kind in facts.plex_detects if kind in off_anywhere)
    if never_types:
        rows[-1]["note"] = _never_note(never_types)
    return rows


def detection_check(facts: MarkerFacts) -> dict[str, Any] | None:
    """The "Plex's own detection" row, or None when Plex's server-wide detection prefs couldn't be read.

    Under "Use ours" Plex's detection overwrites our markers wherever it reaches, and the fix is its server-wide
    Never: turning a library's own setting off instead would hide every skip marker in that library. Under "Keep
    Plex's" Plex's detection is what the user asked for, so there is nothing to warn about.

    Args:
        facts: This server's facts, from :func:`marker_facts`.

    Returns:
        The row, or None when nothing about Plex's detection is known.
    """
    detection_on = facts.plex_detection_on
    if detection_on is None:
        return None

    def row(label: str, *, ok: bool, current: Any = None, recommended: Any = None, **fix: Any) -> dict[str, Any]:
        return readiness_row(
            "markers_plex_detection",
            label,
            severity=RECOMMENDED,
            ok=ok,
            tooltip=DETECTION_TOOLTIP,
            explanation=DETECTION_EXPLANATION,
            current=current,
            recommended=recommended,
            **fix,
        )

    if facts.keep_plex:
        # No value pair: the label says the state, and it holds whether Plex's detection is on or off.
        return row(DETECTION_LABEL_KEEP, ok=True)
    if not detection_on:
        return row(DETECTION_LABEL_OK, ok=True, current="Off", recommended="Off")
    types = facts.detected_types()
    if types == ():
        return row(DETECTION_LABEL_OK_LIBRARIES, ok=True)
    # Libraries whose kind couldn't be read: every type Plex detects server-wide may reach them.
    return row(
        DETECTION_LABEL,
        ok=False,
        current="On",
        recommended="Never",
        reason=DETECTION_REASON,
        actions={"disable": _never_action(types or facts.plex_detects)},
        fix_action="disable",
        fix_label=NEVER_BUTTON,
        # Never changes Plex's detection in every library, not only the ones Intro & Credits goes to.
        bulk=False,
    )


def _install_action(vendor: str, *, update: bool) -> dict[str, Any]:
    """The install (or update) action for a Bridge plugin row.

    An update runs the same endpoint but is named apart: the card waits for an install to make the plugin
    appear, and on an update the plugin is there from the first poll, so it would report success while the
    server is still restarting. ``update_plugin`` tells the card to wait for the row itself to clear instead.
    """
    server = "Jellyfin" if vendor == "jellyfin" else "Emby"
    what = "Updates" if update else "Installs"
    catalogue = "this app's plugin repository" if vendor == "jellyfin" else f"{server}'s plugin catalog"
    return {
        "action": "update_plugin" if update else "install_plugin",
        "args": {},
        "confirm": {
            "kind": "button",
            "phrase": "",
            "body": (
                f"{what} the Media Preview Bridge plugin from {catalogue} and restarts {server} "
                f"(~30 seconds). It is the only way intro and credits markers can reach {server}. "
                "Previews are unaffected either way."
            ),
        },
    }


def outdated_plugin_check(facts: MarkerFacts, *, vendor: str, offer_update: bool) -> dict[str, Any] | None:
    """The "plugin too old" row, or None when the installed plugin does take markers (or isn't known to).

    Args:
        facts: This server's facts, from :func:`marker_facts`.
        vendor: ``"jellyfin"`` or ``"emby"`` — names the server in the confirmation copy.
        offer_update: Whether an update can be started from here (Emby: only when its catalogue lists the
            plugin). False leaves the row with no button, so it carries the shipped
            ``Change in <vendor> UI`` badge.

    Returns:
        The check, or None when there is nothing to say.
    """
    if not facts.on or facts.plugin_takes_markers is not False:
        return None
    actions = {"enable": _install_action(vendor, update=True)} if offer_update else {}
    return readiness_row(
        "markers_plugin_outdated",
        OUTDATED_LABEL,
        severity=RECOMMENDED,
        ok=False,
        tooltip=OUTDATED_TOOLTIP,
        explanation=(
            "<p>The installed Media Preview Bridge build is older than intro and credits markers. Previews keep "
            "working and nothing already published is lost. Markers wait until the plugin is updated to the "
            "newest build.</p>"
        ),
        current=facts.plugin_version or _UNKNOWN_STATE,
        recommended=NEWEST,
        reason=OUTDATED_REASON,
        actions=actions,
        # Pinned rather than inferred: ``servers.js`` would read the string "newest" as truthy and pick
        # ``enable`` by luck, not by contract.
        fix_action="enable" if offer_update else None,
    )


def _missing_plugin_reason(catalog_listed: bool | None) -> str:
    """Why Emby hasn't got the plugin, told apart from a catalogue this app couldn't read."""
    if catalog_listed is True:
        return PLUGIN_MISSING_REASON
    return EMBY_MANUAL_REASON if catalog_listed is False else EMBY_CATALOG_UNREAD_REASON


def emby_plugin_section(facts: MarkerFacts, *, catalog_listed: bool | None = None) -> dict[str, Any] | None:
    """Emby's plugin rows: installed (critical) and, when it is too old for markers, outdated (recommended).

    The section id is ``plugin`` and the first check's ``current`` is ``"not installed"`` or a version — the
    Setup Health install controls read exactly that (``servers.js`` ``_deriveBadgeState``,
    ``_pluginInstalledFromEnvelope``).

    Args:
        facts: This server's facts, from :func:`marker_facts`.
        catalog_listed: Whether Emby's catalogue lists the plugin, when the caller knows it and the capability
            report doesn't (it only carries the fact while the plugin is missing).

    Returns:
        The section (:func:`unchecked_section` when the check failed), or None when Intro & Credits is off or the
        plugin's state isn't known.
    """
    if facts.check_failed:
        return unchecked_section(facts.check_failed)
    if not facts.on:
        return None
    installed = facts.plugin_installed
    if installed is None:
        return None
    listed = facts.catalog_listed if facts.catalog_listed is not None else catalog_listed
    # Same rule as the Edit tab: an Install button only when Emby's catalogue is known to list the plugin,
    # otherwise the row says to install it by hand (``markers_server_tab.js``).
    can_install = listed is True
    checks = [
        readiness_row(
            "markers_plugin_installed",
            EMBY_PLUGIN_LABEL,
            severity=CRITICAL,
            ok=installed,
            tooltip=EMBY_PLUGIN_TOOLTIP,
            explanation=(
                "<p>Media Preview Bridge for Emby is the plugin that carries intro and credits markers to Emby, "
                "which has no API for them. Previews work without it. Install it from Emby's plugin catalog "
                "when Emby lists it. Otherwise the Intro &amp; Credits tab links a guide for copying the file in "
                "by hand. Emby restarts once either way.</p>"
            ),
            current=(facts.plugin_version or "installed") if installed else "not installed",
            recommended="installed",
            reason=None if installed else _missing_plugin_reason(listed),
            actions={"enable": _install_action("emby", update=False)} if (can_install and not installed) else {},
            fix_action="enable" if (can_install and not installed) else None,
        )
    ]
    outdated = outdated_plugin_check(facts, vendor="emby", offer_update=can_install)
    if outdated is not None:
        checks.append(outdated)
    # The subheading the approved pack draws over these rows. Not the plugin's name: that is the first row's label,
    # and the card would print it twice.
    return readiness_envelope(checks, section_id=PLUGIN_SECTION_ID, title="Plugin")
