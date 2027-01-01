"""Tests for library_health.store."""

import json
import threading
import unicodedata

import pytest
from loguru import logger

from media_preview_generator.library_health.models import (
    Cell,
    CellState,
    Feature,
    LibraryResult,
    ServerResult,
    TodoFile,
)
from media_preview_generator.library_health.store import HealthStore


def _result(server_id="s1", todo=None) -> ServerResult:
    lib = LibraryResult(
        "1",
        "Movies",
        "movie",
        10,
        {
            Feature.PREVIEWS: Cell(CellState.COUNTED, total=10, done=6, nothing_found=1, not_showing=2),
            Feature.LOUDNESS: Cell(CellState.OFF, reason="off"),
        },
    )
    return ServerResult(server_id, "Plex", "plex", [lib], todo or [], access="acc", checked_at=5.0, duration_s=1.5)


@pytest.fixture
def store(tmp_path):
    return HealthStore(str(tmp_path / "health.db"))


def test_replace_server_roundtrip(store):
    store.replace_server(_result(todo=[TodoFile(Feature.PREVIEWS, "/a", "A", "9", library_id="1")]))

    loaded = store.load()

    assert len(loaded) == 1
    assert loaded[0].todo == []
    assert loaded[0].access == "acc"
    cell = loaded[0].libraries[0].cells[Feature.PREVIEWS]
    assert (cell.total, cell.done, cell.nothing_found, cell.not_showing, cell.todo) == (10, 6, 1, 2, 3)
    assert loaded[0].libraries[0].cells[Feature.LOUDNESS].state == CellState.OFF


def test_to_dict_has_no_todo_but_cell_has(store):
    result = _result()
    assert "todo" not in result.to_dict()
    assert result.to_dict()["libraries"][0]["cells"]["previews"]["todo"] == 3


def test_replace_is_atomic_on_error(store, monkeypatch):
    store.replace_server(_result(todo=[TodoFile(Feature.PREVIEWS, "/old", "Old", library_id="1")]))
    bad = _result(todo=[TodoFile(Feature.PREVIEWS, "/new", "New", library_id="1")])
    # an unencodable path makes the insert fail after the deletes ran
    object.__setattr__(bad.todo[0], "path", object())

    with pytest.raises(Exception):  # noqa: B017
        store.replace_server(bad)

    assert len(store.load()) == 1
    assert store.list_todo("s1", "1", Feature.PREVIEWS)[1][0].path == "/old"


def test_list_todo_filter_and_paging(store):
    rows = [TodoFile(Feature.PREVIEWS, f"/m/{i:03d}.mkv", f"T{i}", library_id="1") for i in range(250)]
    rows.append(TodoFile(Feature.PREVIEWS, "/m/Special_100%.mkv", "S", library_id="1"))
    # Each matches the search below only if one of its wildcards isn't escaped.
    rows.append(TodoFile(Feature.PREVIEWS, "/m/Special-100%.mkv", "S", library_id="1"))
    rows.append(TodoFile(Feature.PREVIEWS, "/m/Special_1000.mkv", "S", library_id="1"))
    store.replace_server(_result(todo=rows))

    total, page = store.list_todo("s1", "1", Feature.PREVIEWS, offset=100, limit=50)
    assert (total, len(page), page[0].path) == (253, 50, "/m/100.mkv")

    assert store.list_todo("s1", "1", Feature.PREVIEWS, q="SPECIAL_100%")[0] == 1
    assert store.list_todo("s1", "1", Feature.PREVIEWS, q="/m/02")[0] == 10
    assert len(store.list_todo("s1", "1", Feature.PREVIEWS, limit=9999)[1]) == 253
    assert len(store.list_todo("s1", "1", Feature.PREVIEWS, limit=0)[1]) == 1


def test_list_todo_limit_clamped_to_500(store):
    rows = [TodoFile(Feature.PREVIEWS, f"/m/{i:04d}", "t", library_id="1") for i in range(600)]
    store.replace_server(_result(todo=rows))

    assert len(store.list_todo("s1", "1", Feature.PREVIEWS, limit=9999)[1]) == 500


def test_list_todo_separates_not_showing(store):
    store.replace_server(
        _result(
            todo=[
                TodoFile(Feature.PREVIEWS, "/a", "A", "1", library_id="1"),
                TodoFile(Feature.PREVIEWS, "/b", "B", "2", not_showing=True, library_id="1"),
            ]
        )
    )

    assert [t.path for t in store.list_todo("s1", "1", Feature.PREVIEWS)[1]] == ["/a"]
    assert [t.path for t in store.list_todo("s1", "1", Feature.PREVIEWS, not_showing=True)[1]] == ["/b"]


def test_reread_items_distinct(store):
    store.replace_server(
        _result(
            todo=[
                TodoFile(Feature.PREVIEWS, "/a-part1", "A", "42", not_showing=True, library_id="1"),
                TodoFile(Feature.PREVIEWS, "/a-part2", "A", "42", not_showing=True, library_id="1"),
                TodoFile(Feature.PREVIEWS, "/c", "C", "43", library_id="1"),
            ]
        )
    )

    assert store.reread_items("s1") == [("42", "1")]


def test_remove_missing_servers(store):
    store.replace_server(_result("s1", todo=[TodoFile(Feature.PREVIEWS, "/a", "A", library_id="1")]))
    store.replace_server(_result("s2"))

    store.remove_missing_servers({"s2"})

    assert [r.server_id for r in store.load()] == ["s2"]
    assert store.list_todo("s1", "1", Feature.PREVIEWS)[0] == 0


def test_concurrent_use_from_threads(store):
    errors = []

    def work(n):
        try:
            for _ in range(20):
                store.replace_server(_result(f"s{n}", todo=[TodoFile(Feature.PREVIEWS, "/a", "A", library_id="1")]))
                store.load()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(store.load()) == 4


def test_default_store_is_created_once_at_config_dir(tmp_path, monkeypatch):
    from media_preview_generator.library_health import store as store_module

    monkeypatch.setattr(store_module, "_default", None)
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))

    first = store_module.default_store()
    assert store_module.default_store() is first
    assert (tmp_path / "library_health.db").exists()
    monkeypatch.setattr(store_module, "_default", None)


def test_remove_not_showing_lowers_the_stored_count(store):
    rows = [TodoFile(Feature.PREVIEWS, f"/{n}", str(n), str(n), not_showing=True, library_id="1") for n in ("11", "12")]
    store.replace_server(_result(todo=rows))

    store.remove_not_showing("s1", ["11"])

    assert store.load()[0].libraries[0].cells[Feature.PREVIEWS].not_showing == 1
    assert store.reread_items("s1") == [("12", "1")]


def test_not_showing_lookups_use_an_index(store):
    """Review & fix clears and lists rows by item; a full scan per item froze a production server's store for
    minutes."""
    statements: list[str] = []
    store._conn.set_trace_callback(statements.append)
    store.remove_not_showing("s1", ["1"])
    store.reread_paths("s1")
    store._conn.set_trace_callback(None)

    lookups = [sql for sql in statements if sql.startswith(("DELETE FROM todo", "SELECT DISTINCT item_id, path"))]
    assert [sql.split()[0] for sql in lookups] == ["DELETE", "SELECT"]
    for sql in lookups:
        plan = " ".join(row[-1] for row in store._conn.execute(f"EXPLAIN QUERY PLAN {sql}"))
        assert "idx_todo_not_showing" in plan, plan


def test_cell_cant_do_round_trips_and_leaves_todo():
    from media_preview_generator.library_health.models import Cell, CellState

    cell = Cell(CellState.COUNTED, total=10, done=4, nothing_found=3, cant_do=2)
    data = cell.to_dict()
    assert (data["cant_do"], data["todo"]) == (2, 1)
    assert Cell.from_dict(data) == cell
    del data["cant_do"]
    assert Cell.from_dict(data).cant_do == 0


def _big_result(count):
    todo = [TodoFile(Feature.PREVIEWS, f"/media/{i}" + "x" * 200, "T", str(i), library_id="1") for i in range(count)]
    return _result(todo=todo)


def test_old_style_database_is_switched_to_incremental_auto_vacuum(tmp_path):
    import sqlite3

    path = str(tmp_path / "old.db")
    seed = sqlite3.connect(path)
    seed.execute("PRAGMA auto_vacuum=NONE")
    seed.execute("CREATE TABLE servers (server_id TEXT PRIMARY KEY, json TEXT NOT NULL, checked_at REAL NOT NULL)")
    seed.commit()
    seed.close()

    store = HealthStore(path)

    assert store._conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2


def test_wal_is_truncated_after_a_big_replace(tmp_path):
    path = tmp_path / "health.db"
    store = HealthStore(str(path))

    store.replace_server(_big_result(5000))

    assert (tmp_path / "health.db-wal").stat().st_size == 0


def test_file_shrinks_after_replacing_with_a_much_smaller_result(tmp_path):
    path = tmp_path / "health.db"
    store = HealthStore(str(path))
    store.replace_server(_big_result(5000))
    big = path.stat().st_size

    store.replace_server(_big_result(5))

    assert path.stat().st_size < big / 10


def test_old_result_without_voice_loads(store):
    store.replace_server(_result())

    cells = store.load()[0].libraries[0].cells

    assert Feature.VOICE not in cells
    assert cells[Feature.LOUDNESS].state == CellState.OFF


@pytest.mark.parametrize(
    ("path", "search"),
    [
        ("/m/Émile Zola.mkv", "Émile"),
        ("/m/Émile Zola.mkv", "émile"),
        ("/m/Брат.mkv", "Брат"),
        (unicodedata.normalize("NFD", "/m/Engaño.mkv"), "ENGAÑO"),
        ("/m/Engaño.mkv", unicodedata.normalize("NFD", "engaño")),
    ],
)
def test_search_matches_names_beyond_ascii(store, path, search):
    rows = [
        TodoFile(Feature.PREVIEWS, path, "t", library_id="1"),
        TodoFile(Feature.PREVIEWS, "/m/x", "x", library_id="1"),
    ]
    store.replace_server(_result(todo=rows))

    total, page = store.list_todo("s1", "1", Feature.PREVIEWS, q=search)

    assert (total, [entry.path for entry in page]) == (1, [path])


def _store_raw(store, server_id, text):
    with store._conn:
        store._conn.execute("INSERT OR REPLACE INTO servers VALUES (?, ?, 1.0)", (server_id, text))


@pytest.mark.parametrize("unknown", ["feature", "state"])
def test_a_cell_a_newer_release_stored_is_left_out(store, unknown):
    data = _result().to_dict()
    cells = data["libraries"][0]["cells"]
    if unknown == "feature":
        cells["future"] = cells["previews"]
    else:
        cells["loudness"] = {**cells["loudness"], "state": "future"}
    _store_raw(store, "s1", json.dumps(data))

    loaded = store.load()

    expected = {Feature.PREVIEWS, Feature.LOUDNESS} if unknown == "feature" else {Feature.PREVIEWS}
    assert set(loaded[0].libraries[0].cells) == expected


@pytest.mark.parametrize("text", ["not json", "{}", "[]", '{"server_id": "bad", "libraries": [1]}'])
def test_a_row_that_cant_be_read_is_left_out_with_one_warning(store, text):
    store.replace_server(_result("good"))
    _store_raw(store, "bad", text)
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(message.record["message"]), level="WARNING")

    first, second = store.load(), store.load()
    logger.remove(sink)

    assert [r.server_id for r in first] == [r.server_id for r in second] == ["good"]
    assert len(lines) == 1 and "server bad" in lines[0]


def test_a_failure_of_a_feature_this_version_doesnt_have_is_left_out(store):
    store.record_failure(Feature.PREVIEWS, "/a", 1, 2, "x")
    with store._conn:
        store._conn.execute("INSERT INTO permanent_failures VALUES ('future', '/b', 1, 2, 'x', 1.0)")

    assert store.failures() == {(Feature.PREVIEWS, "/a"): (1, 2)}


def test_a_damaged_database_file_is_replaced_by_a_new_store(tmp_path):
    db = tmp_path / "library_health.db"
    db.write_bytes(b"this is not a database, " * 200)

    store = HealthStore(str(db))
    store.replace_server(_result())

    assert [server.server_id for server in store.load()] == ["s1"]
    assert [path.name for path in tmp_path.glob("library_health.db.corrupt-*")] != []


def test_not_covered_round_trips_and_defaults_to_zero(store):
    result = _result()
    result.libraries[0].cells[Feature.CREDITS] = Cell(
        CellState.COUNTED,
        total=10,
        done=4,
        not_covered=5,
        not_covered_folders=("/new/a", "/new/b"),
        not_covered_more_folders=True,
    )
    store.replace_server(result)

    cells = store.load()[0].libraries[0].cells

    cell = cells[Feature.CREDITS]
    assert (cell.not_covered, cell.not_covered_folders, cell.not_covered_more_folders, cell.todo) == (
        5,
        ("/new/a", "/new/b"),
        True,
        1,
    )
    assert cell.to_dict()["not_covered_folders"] == ["/new/a", "/new/b"]
    older_row = Cell.from_dict({"state": "counted", "total": 3})
    assert (older_row.not_covered, older_row.not_covered_folders, older_row.not_covered_more_folders) == (0, (), False)
