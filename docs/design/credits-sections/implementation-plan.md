# Credits sections Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every credits section of a file is found, starts at its first credit card, is proven by credit words, and
is carried as several credits markers through decision, storage, servers, editor and job log.

**Architecture:** A marker type's answer becomes an ordered tuple of non-overlapping spans (`TypeDecision.markers`),
stored one row per span (store schema 4). The credits reader returns word-verified sections; a final decide stage
turns them into the credits answer. Plex and Jellyfin publish every span; Emby publishes the first start.

**Tech Stack:** Python 3.11+, SQLite (`markers/store.py`), Flask API, vanilla JS (`inspector.js`), ffmpeg decode +
PP-OCR text detection/recognition (`markers/credits/`), `tools/markers_eval` harness.

**Spec:** `docs/design/credits-sections/design.md` (approved 2026-12-03). Read it first.

## Global Constraints

- Branch `stevezau/feature-credit-detection-is-incomplete`; one stacked PR per phase against `dev`; the owner merges.
  No release, no version bump, no tag.
- `ruff check . --fix && ruff format .`; type hints on every parameter and return; Google docstrings; loguru only;
  120 columns.
- Every user-visible string follows `.claude/rules/writing.md`; `python scripts/check_prose.py` passes.
- Text written into Plex, Emby or Jellyfin (marker tags, `pv:credits`, segment types, chapter names) does not change.
- Tests: `pytest --no-cov -n 8 tests/markers tests/markers_eval` for every markers change (never more than 8 workers);
  a new module imported by `markers/credits/*.py` goes in `NOT_ANSWER_CODE` or is hashed
  (`tests/markers_eval/test_credits_text.py:496`); `DecodeCache` mirrors any new `frames` keyword, same order and
  default.
- Never write to the prod Plex on `plex`; never delete files under `/data`; lab work uses throwaway containers.
- Architecture Review (`.claude/agents/architecture-review.md`) before the Phase 1 PR (schema migration) and the
  Phase 2 PR (ffmpeg decode, worker concurrency, node protocol). Block on HIGH.
- Constants tuned only on the truth set's `dev` half; the `held` half is read only by the gate.
- `MAX_CREDITS_SPANS = 8`. `CREDITS_TEXT_VERSION` 9 to 10. `NODE_PROTOCOL` 1 to 2. Store `SCHEMA_VERSION` 3 to 4.

## Review Focus

1. A v3 `markers.db` with a locked credits marker, an unlocked intro and a `replaced_decisions` row upgrades to v4
   with every row, lock and `locked_at` kept, and a `.pre-v4.bak` copy beside it. (Task 1.3)
2. The editor saves a type the user never touched: its stored spans come back unchanged (no section dropped). (Task 1.6)
3. A worker node still on protocol 1 is refused with the existing "update the node" message, and the Plex database
   node writes several credits without an update. (Tasks 1.5, 2.6)
4. A file replaced at its path carries all its credits spans over, each fitted to the new length, dropping a span that
   no longer fits. (Task 1.4)
5. A user-locked credits answer is never read again by the credits reader and never re-decided. (Task 2.5)

---

## Phase 0: Truth set and the `sections` judge (no product change)

Truth files are local-only like every existing set: `$MARKERS_EVAL_EVIDENCE/credits/sections_truth.json`. Format:

```json
{"/media/.../Film (2014).mkv": {"sections": [[7584.7, 7694.7], [7790.7, 8098.7], [8142.7, null]],
                                 "half": "dev", "kind": "movie", "note": "mid- and post-credits scenes"}}
```

Times in seconds; `null` end means "to the end of the file"; sections sorted, non-overlapping.

### Task 0.1: Section judging

**Files:**
- Create: `tools/markers_eval/sections.py`
- Test: `tests/markers_eval/test_sections.py`

**Interfaces:**
- Produces:
  - `Span = tuple[float, float | None]`
  - `load_sections_truth(path: str) -> dict[str, SectionsTruth]`; `SectionsTruth(sections: tuple[Span, ...], half: str,
    kind: str, note: str)`; raises `ValueError` on unsorted, overlapping or `half` not in `{"dev", "held"}`.
  - `judge_sections(found: Sequence[Span], truth: Sequence[Span], duration_s: float) -> SectionsVerdict`;
    `SectionsVerdict(start: str, found: int, missed: int, story_sections: int, story_s: float)`.
    `start` is `credits.judge_credits(found[0][0] if found else None, truth[0][0])` (same thresholds, 10 s early,
    30 s late). A truth section is found when a found span overlaps it by at least `min(10.0, half its length)`.
    A found span is a story section when less than half of it lies inside truth sections; `story_s` sums the
    seconds of found spans outside every truth section, ignoring overlaps under `STORY_TOLERANCE_S = 5.0` at each
    edge.
  - `sections_gate(app: Sequence[SectionsVerdict], plex: Sequence[SectionsVerdict]) -> dict[str, bool]` with keys
    `useful_starts`, `story_files`, `sections_found`: app useful starts >= Plex's; files with any story section
    app <= Plex; total found app >= Plex.

- [ ] **Step 1: Write the failing tests**
  - `test_winter_soldier_plex_finds_all_three` : truth `[(7584.7, 7694.7), (7790.7, 8098.7), (8142.7, None)]`,
    found the same, duration 8154.1 → `SectionsVerdict("useful", 3, 0, 0, 0.0)`.
  - `test_app_today_finds_only_the_last` : found `[(8136.9, None)]` → `start == "late"`, `found == 1`, `missed == 2`.
  - `test_scoreboard_counts_as_story` : truth `[(5000.0, None)]`, found `[(4700.0, 4720.0), (5000.0, None)]` →
    `story_sections == 1`, `story_s == 20.0`.
  - `test_edges_within_tolerance_are_not_story` : found `[(4996.0, None)]` vs truth `[(5000.0, None)]` →
    `story_s == 0.0`.
  - `test_truth_rejects_overlap` and `test_truth_rejects_unknown_half` raise `ValueError`.
  - `test_gate_fails_when_app_skips_story_more_often` : two files, app story on both, Plex on one →
    `story_files is False`.
- [ ] **Step 2: Run** `pytest --no-cov -n 0 tests/markers_eval/test_sections.py` — FAIL (module missing).
- [ ] **Step 3: Implement** `tools/markers_eval/sections.py` with the interfaces above.
- [ ] **Step 4: Run** the same command — PASS.
- [ ] **Step 5: Commit** `test(markers_eval): judge credits by section`.

### Task 0.2: `credits-sections` command (Plex's and the app's rows)

**Files:**
- Modify: `tools/markers_eval/__main__.py` (new subcommand beside `credits-text`, `:200`)
- Modify: `tools/markers_eval/plex.py` (`credits_sections(markers) -> tuple[Span, ...]`: every credits marker, the
  `final` one open-ended)
- Modify: `tools/markers_eval/credits_text.py` (reuse `CreditsTextCache`, `_decided`)
- Test: `tests/markers_eval/test_sections_command.py`

**Interfaces:**
- Consumes: Task 0.1; `CreditsTextCache.result()`; `_decided(candidates, duration_ms, is_movie, level)`.
- Produces: `run_credits_sections(truth: Mapping[str, SectionsTruth], *, half: str, cache: CreditsTextCache,
  baseline: Mapping[str, list[PlexMarker]], probe) -> dict` with `summary["rows"][row][kind]` for rows `plex`,
  `text`, `high`, `medium`, each `{files, useful, early, late, missed, found, missed_sections, story_files,
  story_s}`, and `summary["gate"][kind] = sections_gate(...)` for `high` and `medium` against `plex`.
  CLI: `python -m tools.markers_eval credits-sections --half dev|held [--decode gpu|cpu] [--json PATH]`; exit 1 when
  `--half held` and any gate check fails.
  The `text` row reads `result["sections"]` when present, otherwise `[(start_s, end_s)]` (today's reader).
  `_decided` returns every span of `decision.markers` once Phase 1 lands (Task 1.2 updates it).

- [ ] **Step 1: Write the failing tests** with a fake cache and baseline: `test_plex_row_reads_every_credits_marker`
  (three Plex markers → `found == 3`), `test_held_half_gate_failure_exits_1`, `test_dev_half_never_gates`.
- [ ] **Step 2: Run** `pytest --no-cov -n 0 tests/markers_eval/test_sections_command.py` — FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** — PASS; then `pytest --no-cov -n 8 tests/markers_eval` — PASS.
- [ ] **Step 5: Commit** `feat(markers_eval): credits-sections command`.

### Task 0.3: Sample, sheets and labels (data work, no product code)

**Files:**
- Create: `tools/markers_eval/sections_sample.py` (moves `issue449/sheets.py` and the sampling queries in)
- Test: `tests/markers_eval/test_sections_sample.py`

**Interfaces:**
- Produces: `python -m tools.markers_eval sections-sample --plex-db PATH --markers-db PATH --out TSV` (both
  databases read-only copies from a production server: `sqlite3 'file:...?mode=ro'`), groups and sizes:
  `plex_earlier_long` 40 (Plex's first section ≥ 60 s and > 30 s before the app), `plex_earlier_short` 25 (< 60 s),
  `plex_several` 40 (Plex has 2+ sections), `agree` 25 (within 10 s), `episodes_disagree` 20 (Accused (2020) and
  I Survived a Serial Killer first, the old regression series); seeded
  (`--seed 449`), each group split alternately into `dev`/`held`.
  `python -m tools.markers_eval sections-sheets TSV OUT_DIR`: one contact sheet per file (Plex's sections, the gaps,
  the app's start).

- [ ] **Step 1: Write the failing test** `test_sample_is_seeded_and_split_evenly` (fake rows → same picks for the
  same seed, `dev` and `held` differ by at most 1 per group).
- [ ] **Step 2–4:** fail, implement, pass.
- [ ] **Step 5:** copy `plex.db` and `markers.db` read-only from a production server to the scratch cache (never write on the production Plex),
  run the sample, make the sheets, and label every file into `sections_truth.json` by frame check (1 fps
  around every boundary, `ffmpeg -ss` at the boundary ± 5 s when a sheet is unclear). Names over final scenes count
  as credits; epilogue sentences and dedications are story (owner decision 1).
- [ ] **Step 6:** run `credits-sections --half dev` and `--half held`; write the baseline numbers (Plex, app today)
  into `design.md` under a new "Baseline (Phase 0)" heading. Owner spot-checks 20 sheets.
- [ ] **Step 7: Commit** `feat(markers_eval): sample and sheets for the credits sections truth set` (code and the
  design note only; the truth file stays local).

---

## Phase 1: A type's answer is a list of spans (behaviour unchanged)

After this phase every layer carries `tuple[Marker, ...]`; detection still produces at most one credits span, so
every existing test's expected output is unchanged apart from shape.

### Task 1.1: Span rules in the models

**Files:**
- Modify: `media_preview_generator/markers/models.py`
- Test: `tests/markers/test_models.py`

**Interfaces:**
- Produces:
  - `MAX_CREDITS_SPANS = 8`
  - `MarkerType.max_spans` property: `CREDITS` → `MAX_CREDITS_SPANS`, every other type → 1.
  - `ordered_spans(markers: Iterable[Marker]) -> tuple[Marker, ...]`: sorted by `start_ms`.
  - `spans_problem(mtype: MarkerType, markers: Sequence[Marker]) -> str | None`: `None` when valid, else one of
    `"{type} has more than {n} spans"`, `"{type} spans overlap"`, `"a {type} span ends before it starts"`,
    `"a span of another type"` (these reach the API error in Task 1.6, so they follow the writing rules).

- [ ] **Step 1: Failing tests:** `test_credits_allow_eight_spans_and_intro_one`, `test_overlap_is_a_problem`
  (`[0–10 s, 5–20 s]` → `"credits spans overlap"`), `test_touching_spans_are_fine` (`[0–10 s, 10–20 s]` → `None`),
  `test_two_intros_are_a_problem`, `test_ordered_spans_sorts_by_start`.
- [ ] **Step 2–4:** `pytest --no-cov -n 0 tests/markers/test_models.py` fail, implement, pass.
- [ ] **Step 5: Commit** `feat(markers): span rules per marker type`.

### Task 1.2: Decisions carry spans

**Files:**
- Modify: `media_preview_generator/markers/decide.py` (`TypeDecision` `:213`, every constructor listed in the
  survey: `:760,790,937,1029,1035,1103,1115,1448,1306,1542,1544`; `_decided_marker` `:817`; `:1327,1377,1483`;
  `decide()` `:1515`)
- Modify: `tools/markers_eval/{decisions.py:179,credits.py:188,credits_text.py:308,online.py:161}`
- Test: `tests/markers/test_decide.py` and every test file constructing `TypeDecision(` (list in the design survey:
  `test_store.py`, `test_job_log.py`, `test_inspect.py`, `test_carry_over.py`, `test_source_counts.py`,
  `test_locks_vs_kept.py`, `test_store_audio.py`, `test_pipeline.py`, `test_job_runner.py`, `test_missing.py`,
  `test_publisher_contract.py`, `test_publish_now.py`, `test_reconcile.py`, `tests/test_api_inspector.py`,
  `tests/test_inspector_statuses.py`, `tests/test_app.py`)

**Interfaces:**
- Consumes: Task 1.1.
- Produces:
  - `TypeDecision(type, status, markers: tuple[Marker, ...], proposed: Marker | None, reason)`. `markers` is empty
    unless DECIDED. `proposed` stays one span: proposals come from the start rules, which run on one span.
  - `decide(candidates, ctx, locked: Mapping[MarkerType, tuple[Marker, ...]]) -> dict[MarkerType, TypeDecision]`;
    a lock is the user's whole answer, every span returned with `locked=True`; a lock whose spans fail
    `spans_problem` is ignored (as a mistyped lock is today).
  - `_decided_marker(decision) -> Marker` stays private: the one span the start rules work on, valid only before the
    sections stage (asserts `len(decision.markers) == 1`).
  - `_decided(...)` in the harness returns `(spans: tuple[tuple[float, float], ...], decided_by, reason)`.

- [ ] **Step 1: Failing test:** `test_lock_with_two_credits_spans_is_returned_whole`
  (`locked={CREDITS: (m(5000, 5100), m(5200, 6000))}` → `markers` equal both, both `locked=True`).
- [ ] **Step 2: Run** `pytest --no-cov -n 0 tests/markers/test_decide.py -k two_credits` — FAIL.
- [ ] **Step 3:** change `TypeDecision` and `decide()`, then update every constructor and reader above (mechanical:
  `marker=m` → `markers=(m,)`, `marker=None` → `markers=()`, `d.marker` → the spans or `_decided_marker(d)`).
- [ ] **Step 4: Run** `pytest --no-cov -n 8 tests/markers tests/markers_eval tests/test_api_inspector.py
  tests/test_inspector_statuses.py tests/test_app.py` — PASS (callers outside decide fail until Task 1.3–1.6 only
  where they read `.marker`; do those tasks in the same session before running the whole suite).
- [ ] **Step 5: Commit** with Tasks 1.3–1.6 if the suite can't go green alone: `refactor(markers): decisions carry
  spans`.

### Task 1.3: Store schema 4

**Files:**
- Modify: `media_preview_generator/markers/store.py` (`SCHEMA_VERSION` `:32`, `_BACKUP_BEFORE_SCHEMA`/`BACKUP_SUFFIX`
  `:44`, `markers` DDL `:126`, `replaced_decisions` `:258`, `_MIGRATIONS` `:352`, `PreviousDecision` `:487`,
  `_judged` `:1024`, `_keep_replaced_decisions` `:1040`, `replaced_in_place` `:1140`, `previous_decisions_of`
  `:1191`, `save_decisions` `:1586`, `_markers`/`get_markers`/`get_locked` `:1630-1646`, `lock_marker`/`_write_lock`
  `:1650-1661`, `save_user_markers` `:1669`, `unlock_markers` `:1702`, the queries at `:1253,1269,2639,2687`)
- Test: `tests/markers/test_store.py`, `tests/markers/test_store_migration.py` (new)

**Interfaces:**
- Produces:
  - `markers` primary key `(file_id, type, start_ms)`; `replaced_decisions` gains `spans TEXT NOT NULL DEFAULT '[]'`
    (JSON `[[start_ms, end_ms], ...]`) in place of `start_ms`/`end_ms`.
  - `_MIGRATIONS[3]`: rebuild `markers` (create `markers_v4`, copy, drop, rename) and `replaced_decisions` (spans =
    `json_array(json_array(start_ms, end_ms))` when `start_ms IS NOT NULL`, else `'[]'`).
  - `_BACKUP_BEFORE_SCHEMA = 4`, `BACKUP_SUFFIX = ".pre-v4.bak"` (the backup is taken before the first v4 open).
  - `PreviousDecision.spans: tuple[tuple[int, int], ...]` replaces `.marker`.
  - `get_markers(file_id) -> dict[MarkerType, tuple[Marker, ...]]`, `get_locked(...)` the same shape.
  - `save_decisions` replaces a type's unlocked rows with `decision.markers` in one statement group; a locked type is
    still skipped whole.
  - `save_user_markers(file_id, markers: Sequence[Marker]) -> dict[MarkerType, tuple[Marker, ...]]`: groups by type,
    each group checked with `spans_problem` (raises `ValueError(problem)`), replaces every row of that type, locked.
  - `lock_marker(file_id, markers: tuple[Marker, ...])` locks a type's whole answer.
  - Queries that counted one row per type count `DISTINCT file_id`.

- [ ] **Step 1: Failing tests** (`test_store_migration.py`): build a v3 database with the v3 DDL (copy it from
  `git show HEAD:media_preview_generator/markers/store.py`), one locked credits marker with `locked_at`, one unlocked
  intro, one `replaced_decisions` row with a marker and one without; open with `MarkerStore` →
  `get_markers` returns both, the lock and `locked_at` kept, `replaced_in_place` returns `spans == ((a, b),)` and
  `()`, the `.pre-v4.bak` file exists and opens as schema 3. `test_store.py`: `test_two_credits_spans_round_trip`,
  `test_save_user_markers_rejects_overlap`, `test_saving_one_type_keeps_the_others`.
- [ ] **Step 2: Run** `pytest --no-cov -n 0 tests/markers/test_store_migration.py tests/markers/test_store.py` — FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same — PASS.

### Task 1.4: Pipeline, carry-over, job log, Inspector data, source counts

**Files:**
- Modify: `markers/pipeline.py` (`:1043,1256,1374,1427-1442,1478-1520,1587,1633,2485-2597,2858-2870,2918,3446-3460`),
  `markers/carry_over.py` (`:74,159,197-208,246`), `markers/job_log.py` (`:565,610,659,677,692,863`),
  `markers/inspect.py` (`:786-885,1023-1027,1065,1083,1209-1217`), `markers/source_counts.py` (`:58,77`)
- Test: `tests/markers/test_pipeline.py`, `test_carry_over.py`, `test_job_log.py`, `test_inspect.py`,
  `test_source_counts.py`

**Interfaces:**
- Consumes: Tasks 1.2, 1.3.
- Produces:
  - `_publish_to(..., markers: Mapping[MarkerType, tuple[Marker, ...]])`; `project()` gets every span.
  - `_decisions_changed` compares the whole tuple.
  - `carry_over` fits each held span (`_fitted`) and keeps the ones that still fit, in order.
  - `job_log`: one phrase per span, in order: `credits 1:58:37 to 2:15:54, 2:17:07 to the end` (the existing format
    per span joined by `, `); `_by_type` → `dict[MarkerType, tuple[Marker, ...]]`.
  - `inspect._decision_dict` → `"markers": [ {start_ms, end_ms, decided_by, locked}, ... ]` (was `"marker"`).
- Tests: `test_carry_over.py::test_three_credits_spans_carry_over_fitted` (Review Focus 4: spans 100–110 s,
  130–160 s, 170 s–end of a 180 s file onto a 165 s file → two spans kept, the last now to 165 s);
  `test_job_log.py::test_two_credits_spans_are_listed_in_order`; `test_inspect.py::test_decision_lists_every_span`.
- [ ] Steps: failing tests, run, implement, run `pytest --no-cov -n 8 tests/markers` — PASS.

### Task 1.5: Publishers

**Files:**
- Modify: `markers/publishers/base.py` (`agreed_across_versions` `:132-185`: `others` →
  `Mapping[MarkerType, tuple[Marker, ...]] | None`, flatten all spans), `plex_db.py` (`:2278,2487,2530` types),
  `factory.py:23` (type), `emby.py` (`_post_body` `:208`: first credits span by start, named `_first_credits`;
  `projection_note` `:66`: when a file has more than one credits span, note `"Emby shows one credits start: the
  first."` once)
- Test: `tests/markers/test_plex_db_publisher.py`, `tests/markers/test_emby_publisher.py`,
  `tests/markers/test_jellyfin_publisher.py`, `tests/markers/test_publisher_contract.py`

**Interfaces:**
- Tests: `test_jellyfin_writes_one_outro_per_credits_span` (two spans → two `Outro` segments, the last open-ended
  to the duration); `test_emby_gets_the_first_credits_start` (spans 5000 s and 6000 s → `credits_start_ticks ==
  5000_000 * TICKS_PER_MS`); `test_versions_agree_on_two_credits_spans`; Plex already covered by
  `test_several_credits_are_stored_in_start_order_whatever_the_input_order` (keep it passing); the Plex database
  node: `tests/markers/test_plex_remote*.py` round-trips two credits spans with only the last `final`.
- [ ] Steps: failing tests, run, implement, run `pytest --no-cov -n 8 tests/markers` — PASS.

### Task 1.6: API and Inspector read lists

**Files:**
- Modify: `web/routes/api_markers.py` (`_stored_markers` `:469`, `_user_markers` `:489-529`, save `:683`, unlock
  `:766`), `web/static/js/inspector.js` (`:802-848`, `:1094`, `:1366`, `:1554-1583`, Season view `:2301-2418`,
  editor `:2603-2945`)
- Test: `tests/test_api_markers_edit.py`, `tests/test_api_inspector.py`, e2e `tests/e2e/test_inspector*.py`

**Interfaces:**
- Produces:
  - GET payload `markers: {type: [ {start_ms, end_ms, decided_by, locked}, ... ]}`; decisions carry `markers: [...]`.
  - POST `/api/markers/item/markers` accepts several entries of one type; each type's entries are checked with
    `spans_problem`; a failure returns 400 `"Couldn't save the markers: credits spans overlap"`.
  - The editor sends every span of every type it shows; a type the user didn't touch is sent back as stored
    (Review Focus 2). In Phase 1 the editor edits the first span of a type and shows the rest read-only; adding and
    removing sections is Phase 3.
  - Timeline and Season view draw every span (Season view: one chip per span).
- Tests: `test_post_two_credits_spans_saves_both`, `test_post_overlapping_credits_is_400`,
  `test_post_two_intros_is_still_400`, e2e `test_editor_keeps_untouched_credits_spans`.
- [ ] Steps: failing tests, run, implement, run `pytest --no-cov -n 8 tests/test_api_markers_edit.py
  tests/test_api_inspector.py` then `pytest -m e2e -n 8 --no-cov -k inspector` — PASS.

### Task 1.7: Phase 1 close

- [ ] `pytest` (full, 8 workers) — PASS; `ruff check . && ruff format --check .`; `python scripts/check_prose.py`.
- [ ] Architecture Review on the Phase 1 diff; fix HIGH; discuss MED in the PR.
- [ ] Commit (if not already per task) and open PR 1 to `dev`: `refactor(markers): a marker type holds several spans
  (#449)`.

---

## Phase 2: The reader finds sections

Constants marked *dev-tuned* start at the value given and are set on the `dev` half with `credits-sections --half dev`
before the gate run.

### Task 2.1: Credit words

**Files:**
- Create: `media_preview_generator/markers/credits/credit_words.py`
- Modify: `media_preview_generator/markers/credits/cards.py` (`card_kind` beside `is_prose` `:110`)
- Test: `tests/markers/credits/test_credit_words.py` (fixtures: the OCR lines of the 29 windows in
  `issue449/ocr_out.jsonl`, copied as text without paths into `tests/markers/credits/fixtures/credit_cards.json`)

**Interfaces:**
- Produces:
  - `ROLE_WORDS: tuple[str, ...]` (the multilingual list in `issue449/score_words.py`, extended on the `dev` half),
    `has_role(lines: Sequence[str]) -> bool` matching whole words with one edit of tolerance for words of 6+ letters
    (`DIREGCIÓN` → `dirección`), `name_lines(lines) -> int` (2–4 capitalised words, at most 40 characters).
  - `CardKind(Enum)`: `CREDIT`, `PROSE`, `OTHER`; `card_kind(lines: Sequence[str]) -> CardKind`: `PROSE` when
    `is_prose(lines)`, `CREDIT` when `has_role(lines)` or `name_lines(lines) >= 2`, else `OTHER`.
- Tests: `test_every_credit_window_has_a_credit_card` (14 of 15 today plus the Spanish one with fuzzy matching:
  15/15), `test_no_story_window_has_a_credit_card` (14/14), `test_epilogue_sentence_is_prose`,
  `test_one_edit_only_for_long_words` (`"cast"` does not match `"cost"`).
- [ ] Steps: failing tests, run `pytest --no-cov -n 0 tests/markers/credits/test_credit_words.py`, implement, pass,
  add the module to the hashed detector sources (it changes answers), run `pytest --no-cov -n 8 tests/markers_eval`,
  commit `feat(markers): read credit words on a card`.

### Task 2.2: Reading before the roll at 0.5 fps

**Files:**
- Modify: `media_preview_generator/markers/credits/frames.py` (`decode_command`/`decode_rows` gain nothing if `fps`
  is already a parameter; check first and only add one if missing), `tools/markers_eval/decode_cache.py` (mirror)
- Modify: `media_preview_generator/markers/credits/detector.py`
- Test: `tests/markers/credits/test_detector_sections.py`

**Interfaces:**
- Produces: `_dense_rows(path, from_s: float, to_s: float, decode) -> tuple[rule_j.Row, ...]` at `SECTION_FPS = 0.5`,
  320x180, same device, cancel, pause and time limit as the other decodes; reads from the first row with text of
  the keyframe pass (or the tail's start when the keyframes saw none before the roll, bounded below by
  `earliest_start_s`) to the roll's start.

### Task 2.3: Sections

**Files:**
- Modify: `media_preview_generator/markers/credits/detector.py` (`CreditsTextResult` `:133`, `find_credits` `:173`,
  `detect_credits_text` `:957`, candidates `:1118`)
- Modify: `media_preview_generator/markers/credits/rule_j.py` (`stretches(rows, *, scene_min_s) -> list[tuple[int,
  int]]`: rows with any text after overlays, broken only by lit textless frames lasting `SCENE_MIN_S`)
- Test: `tests/markers/credits/test_detector_sections.py`, `tests/markers/credits/test_rule_j.py`

**Interfaces:**
- Produces:
  - `Section(start_s: float, end_s: float | None, words: tuple[str, ...])` (`words`: up to 3 role words or names
    that proved it, for the job log).
  - `CreditsTextResult.sections: tuple[Section, ...]` (new field, default `()`); `start_s`/`end_s` stay and equal
    the section holding the roll, so `_past_prose`, the harness and the online read keep working.
  - `SCENE_MIN_S = 12.0` (*dev-tuned*), `SECTION_READS = 3` frames read per stretch (first, middle, last),
    `SECTION_NAME_CARDS = 2`.
  - A stretch is a section when one read frame is `CREDIT` by a role, or `SECTION_NAME_CARDS` frames by names; a
    section's start and end are refined at 1 fps with the existing start and end walks; the section holding the roll
    keeps the roll's start unless an earlier card of the same stretch is `CREDIT`.
  - `CREDITS_TEXT_VERSION = 10`. `detect_credits_text` returns one `Candidate(CREDITS, start, end,
    Source.CREDITS_TEXT, origin=", ".join(section.words))` per section.
- Tests: synthetic rows (no video): `test_mid_credits_scene_splits_two_sections`,
  `test_story_stretch_without_credit_words_is_dropped`, `test_name_cards_over_footage_make_a_section`,
  `test_dark_textless_frames_never_split`, `test_section_holding_the_roll_keeps_its_start`. Reference clip:
  extend `markers/credits/reference_clips` with a two-section synthetic clip (generated by
  `tools/markers_eval/credits_synth_fixture.py`) and assert two candidates.

### Task 2.4: Decide's sections stage

**Files:**
- Modify: `media_preview_generator/markers/decide.py` (new `_credit_sections` after `_shorten_to_server_markers` in
  `decide()` `:1557`; `_agree` for server markers; rule 7 `:1331`)
- Test: `tests/markers/test_decide_sections.py`

**Interfaces:**
- Produces: `_credit_sections(decision: TypeDecision, sane: list[Candidate], ctx: DecisionContext) -> TypeDecision`
  implementing the design's "Precise rules" list exactly. New reason prefix `SECTIONS_REASON = "credits: {n}
  sections from credit text"`; `shortened_by` and `took_start_from_text` keep parsing (grep both and their tests).
  Rule 7 never moves a start past a `credits_text` section's start. A server candidate that is not that server's
  first credits candidate never counts as agreeing on the start.
- Tests: `test_winter_soldier_gets_three_sections` (candidates: skipdb 8136.9 s–end, Plex's three, credit text's
  three → three spans, first at 7584.7 s); `test_reader_moves_chapter_start_earlier_within_a_section`;
  `test_decided_start_inside_a_scene_is_dropped`; `test_no_sections_keeps_the_decided_span`;
  `test_locked_answer_is_untouched`; `test_rule7_never_passes_a_text_section`.

### Task 2.5: The reader reads every credits answer once

**Files:**
- Modify: `media_preview_generator/markers/pipeline.py` (`LocalDetectorSpec` `:338`: `reads_every_answer: bool =
  False`; `_detector_pending` `:1598`: `asks` also when `spec.reads_every_answer` and the type isn't locked)
- Modify: `media_preview_generator/markers/credits/detector.py` (`credits_text_spec()` `:1326` sets it)
- Test: `tests/markers/test_pipeline_credits_text.py`

**Interfaces:**
- Tests: `test_reader_runs_when_online_and_plex_agree` (the Winter Soldier shape);
  `test_reader_never_runs_on_a_locked_credits_answer` (Review Focus 5); `test_reader_runs_once_per_version`.

### Task 2.6: Worker node protocol 2

**Files:**
- Modify: `media_preview_generator/nodes/protocol.py:26` (`NODE_PROTOCOL = 2`), `nodes/server/ops.py:359`,
  `nodes/remote_ops.py:471-486` (rebuild `sections`)
- Test: `tests/nodes/test_remote_ops.py`, `tests/nodes/test_protocol*.py`

**Interfaces:**
- Tests: `test_credits_result_round_trips_sections`, `test_protocol_1_node_is_refused_with_the_update_message`
  (Review Focus 3).

### Task 2.7: Phase 2 gate and close

- [ ] Tune `SCENE_MIN_S` and the vocabulary on `credits-sections --half dev`; record the values and numbers in
  `design.md`.
- [ ] `credits-sections --half held` — exit 0 (every gate check true). Any failure is reported to the owner as
  measured; nothing is tuned on `held`.
- [ ] Regression: on the whole truth set, no file whose start is `useful` in the Phase 0 baseline (stored per file in
  the `--json` output) becomes early, late or missed. The old 80, 205, Accused and I Survived truth files are no longer
  on disk (searched both media hosts, 2026-12-03), so the sample draws its episodes from Accused and I Survived first
  and this per-file check replaces them.
- [ ] Measure seconds per file on CPU and GPU over the `dev` half; write them in `design.md`.
- [ ] Full `pytest`, ruff, prose check; Architecture Review; PR 2 `feat(markers): find every credits section (#449)`.

---

## Phase 3: Editor and server clients

### Task 3.1: Editor mockup (checkpoint)

- [ ] A static mockup of the credits editor with several sections (add a section, remove one, the last may run to
  the end), shown to the owner with its wording before any code. Build only what the owner approves.

### Task 3.2: Editor build

- Modify: `web/static/js/inspector.js` editor (`:2603-2945`), its CSS and templates.
- e2e tests: `test_add_a_credits_section`, `test_remove_a_credits_section`, `test_overlapping_sections_cant_save`.

### Task 3.3: Client check in the lab

- [ ] Throwaway Jellyfin 10.11 with the plugin and a file with two credits spans: web client prompts twice; check
  Android TV if an emulator is available. Throwaway Emby: one credits start at the first span. Record results in
  `design.md`; open an issue for any client that shows one prompt only.
- [ ] PR 3 `feat(inspector): edit several credits sections (#449)`.

## Phase 4: Ship

- [ ] PRs green on CI (zero failing checks, TZ tests under `TZ=UTC`).
- [ ] After the owner merges: deploy `:dev` to the production server and the remote node per the deploy recipe;
  watch the first jobs' logs.
- [ ] Live audit: sweep the live `markers.db` for each group of the Phase 0 sample (Plex earlier long, short,
  several, agree, episodes) and frame-check 10 of each; The Winter Soldier shows three sections in Plex.
- [ ] Reply on #449 with what changed (after the owner OKs the wording).
