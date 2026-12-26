"""The folder picker follows symlinks, and lists only those that lead somewhere browsable."""

from __future__ import annotations

from media_preview_generator.web.routes import api_system

SHARED_FLASK_APP = True


def test_links_are_listed_when_they_lead_somewhere_browsable(client, auth_headers, tmp_path, monkeypatch):
    sandbox, outside, denied = tmp_path / "sandbox", tmp_path / "outside", tmp_path / "denied"
    for folder in (sandbox / "real", outside, denied):
        folder.mkdir(parents=True)
    (outside / "film.mkv").write_text("v")
    (sandbox / "linked").symlink_to(outside)
    (sandbox / "film.mkv").symlink_to(outside / "film.mkv")
    (sandbox / "secret").symlink_to(denied)
    (sandbox / "broken").symlink_to(tmp_path / "gone")
    (sandbox / "broken.mkv").symlink_to(tmp_path / "gone.mkv")
    # tmp_path can live under /dev/shm, so /dev comes off the list and one scratch folder goes on it.
    denylist = tuple(p for p in api_system._BROWSE_DENYLIST if p != "/dev")
    monkeypatch.setattr(api_system, "_BROWSE_DENYLIST", (*denylist, str(denied)))

    body = client.get(f"/api/system/browse?path={sandbox}&include_files=1", headers=auth_headers).get_json()

    assert [(e["name"], e["is_dir"]) for e in body["entries"]] == [
        ("linked", True),
        ("real", True),
        ("film.mkv", False),
    ]
