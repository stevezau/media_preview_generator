"""Routing rules: send preview files that a CPU handles badly to a GPU worker.

A rule checks a file's MediaInfo details before the file is queued. When it matches, the file gets a
:class:`Requirement`: a GPU worker, how strongly, and a short reason. Every rule asks for a GPU: the dispatcher's wait
turns on whether a GPU worker runs previews (``WorkerPool.runs_kind_on_other_gpu``), so a rule for another kind of
worker needs that answered for it first.

How strongly (``Rule.strength``):

- ``NEEDS``: on a CPU the result is wrong or very slow. The file waits for a GPU worker while one runs previews, even
  a busy one, and goes to any worker only once none does.
- ``PREFERS``: a GPU is only faster. The file waits for a GPU worker while the other workers have other files to
  work on; a worker with nothing else to do takes it (``JobDispatcher._assign_tasks_locked``'s idle pass), so no
  worker sits idle while it waits.

To add a rule, write a function that takes the file's MediaInfo details (None if MediaInfo couldn't open the file)
and returns a short reason, such as "AV1", or None. Then add a :class:`Rule` for it to ``RULES``. The Settings page
lists it with its own switch and ``/api/settings`` saves it under ``routing_rules``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from loguru import logger

from ..processing.generator import read_media_info
from ..processing.hdr_detection import dynamic_range

NEEDS = "needs"
PREFERS = "prefers"
DOLBY_VISION = "dolby_vision"
HDR = "hdr"


@dataclass(frozen=True)
class Requirement:
    """What a file's routing rules want from its worker: a GPU, how strongly, and why.

    Attributes:
        reason: Why, for the job card and log, e.g. "Dolby Vision Profile 5".
        needs: A ``NEEDS`` rule matched: the file waits for a GPU worker even when others have nothing to do.
    """

    reason: str
    needs: bool


@dataclass(frozen=True)
class Rule:
    """A routing rule. The Settings page lists each one with its own switch.

    Attributes:
        id: Its key in the ``routing_rules`` setting.
        title: Its name on the Settings page.
        description: One line there: which files it matches and what happens to them.
        strength: ``NEEDS`` or ``PREFERS`` (see the module docstring).
        default: Its switch when the user hasn't set it.
        match: ``media_info -> reason or None``; ``media_info`` is None when MediaInfo couldn't open the file.
    """

    id: str
    title: str
    description: str
    strength: str
    default: bool
    match: Callable[[Any], str | None]


def _video_track(media_info: Any) -> Any:
    tracks = getattr(media_info, "video_tracks", None) or []
    return tracks[0] if tracks else None


def dolby_vision_reason(media_info: Any) -> str | None:
    """ "Dolby Vision Profile 5" for Dolby Vision that declares no transfer curve, else None.

    Only an RPU-aware tone mapper gets its colours right: a GPU's (CUDA, OpenCL or hardware Vulkan). A CPU worker
    decodes every frame in software and, without hardware Vulkan, makes green and purple thumbnails. Dolby Vision with
    an HDR10 or HLG base takes the HDR path, which a CPU handles correctly. Dolby Vision on a video that declares an SDR
    curve is SDR.
    """
    track = _video_track(media_info)
    if (
        track is not None
        and dynamic_range(track.hdr_format, getattr(track, "hdr_format_profile", None), track.transfer_characteristics)
        == "dv_profile5"
    ):
        return "Dolby Vision Profile 5"
    return None


def hdr_reason(media_info: Any) -> str | None:
    """ "HDR" for HDR10, HDR10+, HLG, or Dolby Vision with an HDR10 or HLG base; else None.

    The same fields ``generate_images`` picks its tone mapping from. A CPU decodes only keyframes of these and tone
    maps them in software: correct, a few times slower than SDR. Profile 5 is :func:`dolby_vision_reason`'s.
    """
    track = _video_track(media_info)
    if (
        track is not None
        and dynamic_range(track.hdr_format, getattr(track, "hdr_format_profile", None), track.transfer_characteristics)
        == "hdr"
    ):
        return "HDR"
    return None


RULES: tuple[Rule, ...] = (
    Rule(
        id=DOLBY_VISION,
        title="Dolby Vision Profile 5 needs a GPU",
        description=(
            "These files wait for a GPU worker, even a busy one. A CPU is much slower on them and usually gets the "
            "colours wrong. They go to a CPU worker only when no GPU worker can take them."
        ),
        strength=NEEDS,
        default=True,
        match=dolby_vision_reason,
    ),
    Rule(
        id=HDR,
        title="HDR prefers a GPU",
        description=(
            "HDR files wait for a GPU worker while your CPU workers have other files to work on. A CPU worker with "
            "nothing else to do takes one."
        ),
        strength=PREFERS,
        default=False,
        match=hdr_reason,
    ),
)


def rule_states(saved: object) -> dict[str, bool]:
    """Each rule's switch: as saved in the ``routing_rules`` setting, else the rule's default.

    Only a saved ``True`` or ``False`` counts; a saved id no rule has is left out.

    Args:
        saved: The setting's value: rule id -> on.

    Returns:
        Rule id -> on, for every rule in ``RULES``.
    """
    states = saved if isinstance(saved, dict) else {}
    return {rule.id: states[rule.id] if isinstance(states.get(rule.id), bool) else rule.default for rule in RULES}


def profile5_waits_for_gpu(saved: object) -> bool:
    """Whether Dolby Vision Profile 5 files wait for a GPU worker under the saved ``routing_rules`` setting.

    Args:
        saved: The setting's value: rule id -> on.
    """
    return rule_states(saved)[DOLBY_VISION]


def file_requirement(path: str, config: Any) -> Requirement | None:
    """What ``path`` wants from its worker, by the rules ``config.routing_rules`` switches on, or None.

    With a rule on, MediaInfo reads the file once, and only its headers (``parse_speed=0``): a 90 MB file costs 0.2 MB
    rather than the 15 MB of a default parse. Never raises: a rule that fails is logged and skipped, because the
    checking stage must queue every file it checked.

    Args:
        path: The file.
        config: The job's ``Config``.

    Returns:
        The reasons of every rule that matched, needed if any ``NEEDS`` rule matched; None when none did.
    """
    states = rule_states(getattr(config, "routing_rules", None))
    enabled = [rule for rule in RULES if states[rule.id]]
    if not enabled:
        return None
    try:
        media_info = read_media_info(path, parse_speed=0)
    except Exception as exc:
        logger.debug("MediaInfo couldn't open {} for the routing rules ({}: {})", path, type(exc).__name__, exc)
        media_info = None
    reasons: list[str] = []
    needs = False
    for rule in enabled:
        try:
            reason = rule.match(media_info)
        except Exception as exc:
            logger.warning(
                "Routing rule {} failed on {}, so it was skipped: {}: {}", rule.id, path, type(exc).__name__, exc
            )
            continue
        if reason:
            reasons.append(reason)
            needs = needs or rule.strength == NEEDS
    return Requirement(", ".join(reasons), needs) if reasons else None
