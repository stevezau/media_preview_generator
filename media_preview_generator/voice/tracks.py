"""Which audio track of a part Plex analyses for voice activity, and Plex's language codes."""

from __future__ import annotations

from collections.abc import Sequence
from typing import NamedTuple


class AudioTrack(NamedTuple):
    """One audio stream of a Plex part. ``index`` is ``media_streams.index``, the stream's place in the file."""

    stream_id: int
    index: int  # type: ignore[assignment]  # field name shadows tuple.index; renaming would change the API
    codec: str
    language: str | None


# ISO 639-2 codes (bibliographic, then terminologic where they differ) to ISO 639-1, the form Plex's account default
# uses.
_THREE_TO_TWO = {
    "aar": "aa", "abk": "ab", "afr": "af", "aka": "ak", "alb": "sq", "sqi": "sq", "amh": "am", "ara": "ar",
    "arg": "an", "arm": "hy", "hye": "hy", "asm": "as", "ava": "av", "ave": "ae", "aym": "ay", "aze": "az",
    "bak": "ba", "bam": "bm", "baq": "eu", "eus": "eu", "bel": "be", "ben": "bn", "bis": "bi", "bos": "bs",
    "bre": "br", "bul": "bg", "bur": "my", "mya": "my", "cat": "ca", "cha": "ch", "che": "ce", "chi": "zh",
    "zho": "zh", "chu": "cu", "chv": "cv", "cor": "kw", "cos": "co", "cre": "cr", "cze": "cs", "ces": "cs",
    "dan": "da", "div": "dv", "dut": "nl", "nld": "nl", "dzo": "dz", "eng": "en", "epo": "eo", "est": "et",
    "ewe": "ee", "fao": "fo", "fij": "fj", "fin": "fi", "fre": "fr", "fra": "fr", "fry": "fy", "ful": "ff",
    "geo": "ka", "kat": "ka", "ger": "de", "deu": "de", "gla": "gd", "gle": "ga", "glg": "gl", "glv": "gv",
    "gre": "el", "ell": "el", "grn": "gn", "guj": "gu", "hat": "ht", "hau": "ha", "heb": "he", "her": "hz",
    "hin": "hi", "hmo": "ho", "hrv": "hr", "hun": "hu", "ibo": "ig", "ice": "is", "isl": "is", "ido": "io",
    "iii": "ii", "iku": "iu", "ile": "ie", "ina": "ia", "ind": "id", "ipk": "ik", "ita": "it", "jav": "jv",
    "jpn": "ja", "kal": "kl", "kan": "kn", "kas": "ks", "kau": "kr", "kaz": "kk", "khm": "km", "kik": "ki",
    "kin": "rw", "kir": "ky", "kom": "kv", "kon": "kg", "kor": "ko", "kua": "kj", "kur": "ku", "lao": "lo",
    "lat": "la", "lav": "lv", "lim": "li", "lin": "ln", "lit": "lt", "ltz": "lb", "lub": "lu", "lug": "lg",
    "mac": "mk", "mkd": "mk", "mah": "mh", "mal": "ml", "mao": "mi", "mri": "mi", "mar": "mr", "may": "ms",
    "msa": "ms", "mlg": "mg", "mlt": "mt", "mon": "mn", "nau": "na", "nav": "nv", "nbl": "nr", "nde": "nd",
    "ndo": "ng", "nep": "ne", "nno": "nn", "nob": "nb", "nor": "no", "nya": "ny", "oci": "oc", "oji": "oj",
    "ori": "or", "orm": "om", "oss": "os", "pan": "pa", "per": "fa", "fas": "fa", "pli": "pi", "pol": "pl",
    "por": "pt", "pus": "ps", "que": "qu", "roh": "rm", "rum": "ro", "ron": "ro", "run": "rn", "rus": "ru",
    "sag": "sg", "san": "sa", "sin": "si", "slo": "sk", "slk": "sk", "slv": "sl", "sme": "se", "smo": "sm",
    "sna": "sn", "snd": "sd", "som": "so", "sot": "st", "spa": "es", "srd": "sc", "srp": "sr", "ssw": "ss",
    "sun": "su", "swa": "sw", "swe": "sv", "tah": "ty", "tam": "ta", "tat": "tt", "tel": "te", "tgk": "tg",
    "tgl": "tl", "tha": "th", "tib": "bo", "bod": "bo", "tir": "ti", "ton": "to", "tsn": "tn", "tso": "ts",
    "tuk": "tk", "tur": "tr", "twi": "tw", "uig": "ug", "ukr": "uk", "urd": "ur", "uzb": "uz", "ven": "ve",
    "vie": "vi", "vol": "vo", "wel": "cy", "cym": "cy", "wln": "wa", "wol": "wo", "xho": "xh", "yid": "yi",
    "yor": "yo", "zha": "za", "zul": "zu",
}  # fmt: skip
# Plex's "no language" values.
_NO_LANGUAGE = frozenset({"", "zxx", "und"})


def language_key(code: str | None) -> str | None:
    """Plex's language code reduced to what two codes are compared by.

    Args:
        code: A Plex language such as ``en``, ``en-US``, ``es-419``, ``ger`` or ``zxx``; None or "" is no language.

    Returns:
        The lowercase primary language in its two-letter form where ISO 639-2 has one, or None for no language.
    """
    primary = (code or "").strip().lower().split("-", 1)[0]
    if primary in _NO_LANGUAGE:
        return None
    return _THREE_TO_TWO.get(primary, primary)


def choose_track(
    tracks: Sequence[AudioTrack], *, selected_stream_id: int | None, default_language: str | None
) -> tuple[AudioTrack, str] | None:
    """The track Plex analyses: the account's selected one, else the first in its default language, else the first.

    Args:
        tracks: The part's audio tracks.
        selected_stream_id: The account's selected audio stream for this part, if any.
        default_language: The account's default audio language.

    Returns:
        The track and why it was chosen ("selected", "language" or "first"), or None without tracks.
    """
    ordered = sorted(tracks, key=lambda track: track.index)
    if not ordered:
        return None
    if selected_stream_id is not None:
        for track in ordered:
            if track.stream_id == selected_stream_id:
                return track, "selected"
    wanted = language_key(default_language)
    if wanted is not None:
        for track in ordered:
            if language_key(track.language) == wanted:
                return track, "language"
    return ordered[0], "first"


def fallback_tracks(tracks: Sequence[AudioTrack], chosen: AudioTrack) -> list[tuple[AudioTrack, str]]:
    """The other tracks to try, in order, when ffmpeg can't decode the chosen one.

    Args:
        tracks: The part's audio tracks.
        chosen: The track ``choose_track`` picked.

    Returns:
        Each other track with why it comes next: first the tracks in the chosen track's language (by index), then the
        rest (by index). A chosen track without a language has no same-language tracks.
    """
    wanted = language_key(chosen.language)
    others = [track for track in sorted(tracks, key=lambda track: track.index) if track.stream_id != chosen.stream_id]
    same = [track for track in others if wanted is not None and language_key(track.language) == wanted]
    rest = [track for track in others if track not in same]
    return [(track, "another track in the same language") for track in same] + [
        (track, "the next track") for track in rest
    ]
