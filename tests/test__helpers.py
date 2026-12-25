"""Tests for the path guard in web/routes/_helpers.py."""

import os


class TestSafeResolveWithin:
    """Security tests for ``_safe_resolve_within`` — the actual path-traversal
    boundary that webhook + API routes call before opening user-supplied paths.

    ``sanitize_path`` (above) is a cosmetic separator-conversion helper only.
    The security contract is enforced here:
    - rejects null-byte injection (PEP 446 / CWE-158)
    - rejects ``..`` escapes after normpath collapse
    - rejects absolute paths that point outside ``allowed_root``
    - rejects symlink escapes (realpath resolves links before the guard)
    - allows exact-root match
    - allows root=='/' (catch-all)
    """

    def test_null_byte_injection_returns_none(self, tmp_path):
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        result = _safe_resolve_within(f"{tmp_path}/foo\x00.mkv", str(tmp_path))
        assert result is None, "null-byte must short-circuit BEFORE realpath"

    def test_dotdot_traversal_rejected(self, tmp_path):
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        # /tmp/pytest-of-data/.../allowed/../../../etc/passwd → /etc/passwd
        result = _safe_resolve_within(f"{tmp_path}/../../../../../../etc/passwd", str(tmp_path))
        assert result is None, "dot-dot traversal must be rejected"

    def test_absolute_path_outside_root_rejected(self, tmp_path):
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        result = _safe_resolve_within("/etc/passwd", str(tmp_path))
        assert result is None, "absolute path outside root must be rejected"

    def test_symlink_escape_rejected(self, tmp_path):
        """Symlinks pointing outside ``allowed_root`` must be rejected after realpath."""
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        root = tmp_path / "root"
        root.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("secret")

        link = root / "evil-link"
        link.symlink_to(outside)

        # The link itself is INSIDE allowed_root, but realpath resolves it
        # to ``outside``, which is NOT — must be rejected.
        result = _safe_resolve_within(str(link / "secret.txt"), str(root))
        assert result is None, "symlink escape must be caught by realpath guard"

    def test_path_inside_root_allowed(self, tmp_path):
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        target = tmp_path / "subdir" / "file.mkv"
        target.parent.mkdir()
        target.touch()

        result = _safe_resolve_within(str(target), str(tmp_path))
        assert result is not None
        assert result == str(target.resolve()), "valid in-root path must resolve to its realpath"

    def test_exact_root_match_allowed(self, tmp_path):
        """Exact root match returns the resolved root path (not just non-None).

        The old ``is not None`` check passed for any non-None return, so a
        regression that returned ``""`` or ``"/"`` would slip through.
        Production returns ``os.path.realpath(allowed_root)`` when input
        equals root — pin that contract.
        """
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        result = _safe_resolve_within(str(tmp_path), str(tmp_path))
        assert result == os.path.realpath(str(tmp_path)), f"exact root match must return realpath(root); got {result!r}"

    def test_root_equals_filesystem_root_allows_anything(self, tmp_path):
        """When ``allowed_root='/'`` the guard is a no-op (intentional —
        operators who want unconstrained file access set MEDIA_ROOT='/')."""
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        target = tmp_path / "x.mkv"
        target.touch()
        assert _safe_resolve_within(str(target), "/") == os.path.realpath(str(target))

    def test_relative_path_is_resolved_against_cwd_before_the_check(self, tmp_path, monkeypatch):
        """A relative path is normalised and anchored at the CWD; a ``..`` that stays inside the root is fine."""
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        sub = tmp_path / "sub"
        sub.mkdir()
        (sub / "x.mkv").touch()
        monkeypatch.chdir(tmp_path)

        assert _safe_resolve_within("sub/../sub/x.mkv", str(tmp_path)) == os.path.realpath(str(sub / "x.mkv"))
        assert _safe_resolve_within("../outside.mkv", str(tmp_path)) is None

    def test_prefix_confusion_with_sibling_path_rejected(self, tmp_path):
        """A path that shares the allowed_root's name as a PREFIX but is in
        a sibling directory must be rejected.

        Classic security boundary bug — without the trailing separator
        in the startswith check (``root_real + os.sep``), an allowed_root of ``/data`` would let ``/data-attacker``
        through because ``"/data-attacker".startswith("/data")`` is True.
        Production correctly appends the os.sep to defeat this; the
        test pins it so a refactor that drops the sep is caught loudly.
        """
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        root = tmp_path / "root"
        root.mkdir()
        sibling = tmp_path / "root-evil"
        sibling.mkdir()
        (sibling / "secret.txt").write_text("secret")

        # ``root-evil/secret.txt`` is OUTSIDE ``root`` despite the shared name prefix.
        result = _safe_resolve_within(str(sibling / "secret.txt"), str(root))
        assert result is None, (
            f"prefix confusion: {sibling}/secret.txt was allowed under {root} — "
            "the trailing-separator guard at _helpers.py is missing or broken"
        )

    def test_nonexistent_path_inside_root_still_resolves(self, tmp_path):
        """A path that doesn't exist on disk yet must still resolve when it
        WOULD be inside allowed_root — webhook routes are called for
        files Sonarr/Radarr just downloaded, and the BIF write path
        always references not-yet-existing output filenames.

        ``os.path.realpath`` of a nonexistent path returns the path
        as-given (with .. collapsed). The startswith guard should still
        pass cleanly. A regression that started requiring the path to
        exist would break every fresh-download webhook.
        """
        from media_preview_generator.web.routes._helpers import _safe_resolve_within

        not_yet = tmp_path / "subdir" / "fresh_download.mkv"
        # Don't create it — that's the whole point.
        result = _safe_resolve_within(str(not_yet), str(tmp_path))
        assert result == os.path.realpath(not_yet)
