"""``MarkerStore.published_items`` answers from one moment of markers.db, however long its disk checks take."""

from media_preview_generator.markers import store as store_mod
from media_preview_generator.markers.decide import DecisionStatus, TypeDecision
from media_preview_generator.markers.models import FileIdentity, MarkerType
from media_preview_generator.markers.store import MarkerStore


def test_a_write_during_the_disk_checks_is_not_mixed_into_the_answer(tmp_path, monkeypatch):
    store = MarkerStore(str(tmp_path / "markers.db"))
    record = store.upsert_file(FileIdentity("/m/a.mkv", 1, 1), duration_ms=1, season_key=None, is_movie=False)
    store.set_publish_state(record.id, "plex-1", item_id="7", markers=[], status="written")
    kept = TypeDecision(MarkerType.INTRO, DecisionStatus.DISABLED, (), None, "kept Plex's own marker")
    store.save_decisions(record.id, {MarkerType.INTRO: kept}, settings_fingerprint="f")
    store.set_item_publish_state("plex-1", "7", [], "written", item_files=["/m/a.mkv"])

    def a_version_arrives_while_the_disk_is_read(_path):
        store.set_item_publish_state("plex-1", "7", [], "written", item_files=["/m/a.mkv", "/m/b.mkv"])
        return 1, 1

    monkeypatch.setattr(store_mod, "disk_identity", a_version_arrives_while_the_disk_is_read)
    try:
        (row,) = store.published_items("plex-1")
    finally:
        store.close()

    assert row.own_types == frozenset({MarkerType.INTRO})
    assert row.item_files == ("/m/a.mkv",)
