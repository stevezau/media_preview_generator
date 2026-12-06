# Results Versions Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** After an upgrade no feature redoes a finished file on its own; one bell card and one settings line per feature offer to redo only the older results.

**Architecture:** A new package `media_preview_generator/results_versions/` holds the registry (current version per feature), the settings state (`seen`, `since`, `offer`, `redone`), the "how many or which are older" report, and the Redo/Keep actions. Each feature gets a `redo_older` job option: normal jobs hold older results, a job started with `redo_older` redoes exactly the older ones, and a forced run (Inspector Regenerate preview, Re-detect) redoes everything as it does today. A new settings schema v25 seeds the state. Notifications gain per-section POST buttons.

**Tech Stack:** Python 3.11, Flask, sqlite (markers.db, loudness.db), vanilla JS (`notifications.js`), pytest + xdist, Playwright e2e, ruff.

**Spec:** `docs/design/results-versions/design.md` (read it fully, including "Decisions from the builder check"). Project rules: `.claude/CLAUDE.md`, `.claude/rules/writing.md`, `.claude/rules/testing.md`, `.claude/rules/commenting.md`.

## Global Constraints

- Worktree `/home/data/workspace/plex_generate_vid_previews/.claude/worktrees/results-versions`, branch `stevezau/results-versions`. Commit per task on the branch. Never push. Never commit `.env` or secrets.
- Tests: `/home/data/.venv/bin/python -m pytest --no-cov -n 8 <paths>` (8 workers max, shared box). E2E: `-m e2e -n 0 --no-cov`. Run `ruff check . --fix && ruff format .` before each commit. External dependencies (Plex, FFmpeg, filesystem) are mocked.
- Registry versions start at: `previews` 1, `chapter_thumbnails` 1, `loudness` 1, `intro_credits` = the pair (`CREDITS_TEXT_VERSION`, `SEASON_AUDIO_ANSWER_VERSION`).
- State per feature in settings key `results_versions`: `{"seen": version, "since": iso_time, "offer": "pending" | "redo" | "keep" | null, "redone": iso_time | null}`. A feature whose current version is greater than `seen` gets `seen` = current, `since` = now, `offer` = "pending" (a re-bump also resets `redone`). A rolled-back app (current below `seen`) changes nothing.
- Settings schema 24 to 25. `upgrade._CURRENT_SCHEMA_VERSION` = 25. The migration returns no notes, so no "Settings migrated" card appears for it.
- Normal runs never redo for a version reason. Only `redo_older` jobs and forced runs redo. Cheap Intro & Credits re-checks (server markers `READER_VERSION`, online `PARSER_VERSION`, `CHAPTER_RULES_VERSION`, `DECIDE_RULES_VERSION`) stay automatic.
- Never touch: locked Intro & Credits markers, Plex's own chapter images, Plex's own loudness analysis. Write only preview outputs.
- Card copy: title "This update improves results"; buttons "Redo them" and "Keep"; settings button "Redo". Lines: "{n:,} files were read by an earlier version of Intro & Credits." / "Previews made before {d MMM yyyy} use an earlier version." / "Chapter thumbnails made before {d MMM yyyy} use an earlier version." / "{n:,} audio tracks were analyzed by an earlier version of loudness analysis." Errors read `Couldn't <verb> <thing>: <reason>`.
- All user-facing strings follow `.claude/rules/writing.md` (no dashes as punctuation, sentence case, glossary names, no history words, no padding). `python scripts/check_prose.py` must pass.
- Job log lines keep their `LEVEL - ` prefix.
- Architecture Review is required (settings schema, job runner, Plex-adjacent writes): Task 12.

## Review Focus

Failure modes the spec implies that no spec sentence tests, most likely first. Each has its test in the named task.

1. A user who changes the credits window (a setting, not an upgrade) must still get automatic re-reads; only a code-version difference is held. Task 2.
2. Double-clicking Redo, or Redo on the card and the settings line together, must not start two jobs for one feature. Task 7.
3. A hand-edited, truncated or wrong-typed `results_versions` value, or an unreadable `markers.db` / `loudness.db`, must never stop start-up or the bell; the feature just shows nothing. Tasks 1, 2, 5, 7.
4. A feature turned off everywhere (or a Plex server without chapter thumbnails) must never be offered in the card or the settings line. Task 7.
5. A redo job on a Plex bundle written by a network share with a skewed clock must not loop: a file the redo just rewrote is never "older" again. Task 3.

---

## File structure

- Create `media_preview_generator/results_versions/{__init__,registry,state,report,actions}.py`: registry, settings state, older report, Redo/Keep.
- Create `media_preview_generator/loudness/measured.py`: per-stream results version store (sibling of `silent.py`).
- Create `media_preview_generator/web/routes/api_results_versions.py`: three endpoints.
- Create `media_preview_generator/web/static/js/results_versions.js`: settings lines.
- Modify per task below. Tests go in `tests/test_results_versions_*.py` and `tests/e2e/test_results_versions.py`.

---

### Task 1: Registry and settings state

**Files:**
- Create: `media_preview_generator/results_versions/__init__.py` (empty docstring only; no heavy imports)
- Create: `media_preview_generator/results_versions/registry.py`
- Create: `media_preview_generator/results_versions/state.py`
- Modify: `media_preview_generator/web/app.py:~811` (call `sync_versions()` right after `run_migrations(sm)`)
- Test: `tests/test_results_versions_state.py`

**Interfaces:**
- Produces (`registry.py`; module top level imports nothing heavy so owners can import the constants):
  - `PREVIEWS_VERSION = 1`, `CHAPTER_THUMBNAILS_VERSION = 1`, `LOUDNESS_VERSION = 1` (the only place a developer bumps these).
  - `Version = tuple[int, ...]`
  - `@dataclass(frozen=True) class Feature: key: str; label: str; improvement: str; baseline: Version | None`. `improvement` is one sentence fragment without a final period (card text), `baseline` is the version at which `improvement` may be empty (None = never empty).
  - `FEATURES: dict[str, Feature]` in order `previews`, `chapter_thumbnails`, `intro_credits`, `loudness`. Labels: "Previews", "Chapter thumbnails", "Intro & Credits", "Loudness analysis". Only `intro_credits` has a non-empty `improvement` now: "better credits detection" (`baseline=None`); the others have `improvement=""`, `baseline=(1,)`.
  - `current_version(key: str) -> Version`: `(PREVIEWS_VERSION,)` etc.; `intro_credits` is `(CREDITS_TEXT_VERSION, SEASON_AUDIO_ANSWER_VERSION)` imported lazily inside the function.
- Produces (`state.py`):
  - `@dataclass(frozen=True) class FeatureState: seen: Version; since: str; offer: str | None; redone: str | None`
  - `read_state() -> dict[str, FeatureState]`: parses `results_versions` from settings; a missing feature, wrong type, or unparsable value is left out (never raises).
  - `sync_versions(now: datetime | None = None) -> list[str]`: for each feature, creates a missing entry (`seen`=current, `since`=now, `offer`=None, `redone`=None) and turns a feature pending (as in Global Constraints) when any component of its current version is greater than the same component of `seen`. Returns the keys that became pending. One lock around the read-modify-write.
  - `set_offer(feature: str, offer: str) -> None` (`"redo"` or `"keep"` only; ValueError otherwise), `mark_redone(feature: str, now: datetime | None = None) -> None`, `keep_all_pending() -> list[str]` (every `offer == "pending"` becomes `"keep"`; returns the keys).
  - All writes go through `get_settings_manager().apply_changes(updates=...)`.

- [ ] **Step 1: Write failing tests** in `tests/test_results_versions_state.py` (settings manager on `tmp_path`, as other settings tests do):
  - `test_sync_creates_missing_entries_without_offer`: empty settings, `sync_versions()` returns `[]`, every feature has `seen == current_version(key)`, `offer is None`.
  - `test_bump_sets_pending_and_resets_since_and_redone`: store `seen=(1,)`, `offer="keep"`, `redone="2026-01-01T00:00:00+00:00"` for `previews`, monkeypatch `registry.PREVIEWS_VERSION = 2`; `sync_versions(now)` returns `["previews"]`; entry has `seen=(2,)`, `since == now.isoformat()`, `offer == "pending"`, `redone is None`.
  - `test_intro_credits_pair_any_component_bump_is_pending`: seen `[14, 5]` vs current `(14, 6)` is pending; seen `[15, 6]` vs `(14, 6)` (rollback) changes nothing.
  - `test_garbage_value_is_ignored_not_raised`: `results_versions` set to `"x"`, to `{"previews": 5}`, and to `{"previews": {"seen": "a"}}`: `read_state()` returns `{}` or skips the entry, `sync_versions()` repairs it and never raises.
  - `test_keep_all_pending_only_touches_pending`: one pending, one redo; returns only the pending key, which becomes `"keep"`.
  - `test_every_feature_with_a_bumped_version_has_an_improvement_line`: for each `Feature`, `improvement` is non-empty unless `current_version(key) == feature.baseline`; non-empty lines contain no `—`, `–`, and pass `scripts/check_prose.py`'s checks (import its checker function).
- [ ] **Step 2:** Run `pytest --no-cov -n 0 tests/test_results_versions_state.py`; expect FAIL (module missing).
- [ ] **Step 3:** Implement `registry.py` and `state.py` as specified. `current_version` reads the module constants at call time (tests monkeypatch them).
- [ ] **Step 4:** In `web/app.py`, call `from ..results_versions.state import sync_versions` then `sync_versions()` immediately after `run_migrations(sm)`, inside a `try/except Exception` that logs a warning with `logger.warning("Couldn't record the results versions: {}", exc)` and carries on.
- [ ] **Step 5:** Run the Step 2 command; expect PASS. Run `pytest --no-cov -n 8 tests/test_app*.py`; expect PASS.
- [ ] **Step 6: Commit** `feat: results versions registry and settings state`.

---

### Task 2: Intro & Credits holds older answers, redoes them on `redo_older`

**Files:**
- Modify: `media_preview_generator/markers/versions.py` (expensive rules + count helper)
- Modify: `media_preview_generator/markers/pipeline.py` (`PipelineContext.redo_older`, the version comparisons at ~1366, ~1591, ~1598; `build_context` ~1022)
- Modify: `media_preview_generator/markers/triggers.py` (`create_intro_credits_job(..., redo_older: bool = False)`; config key `"redo_older"`)
- Modify: `media_preview_generator/markers/job_runner.py` (~1551 pass `redo_older=bool(cfg.get("redo_older"))`; retry creation ~338 carries it)
- Modify: `media_preview_generator/web/routes/api_markers.py` (~171: body field `redo_older`, parsed with `_param_to_bool`)
- Test: `tests/test_results_versions_markers.py`

**Interfaces:**
- Consumes: Task 1 `registry.current_version`.
- Produces:
  - `versions.EXPENSIVE_KEYS = frozenset({"credits_text", "season_audio"})`.
  - `versions.count_files_with_older_answers(db_path: str) -> int | None`: opens `markers.db` read-only (`file:...?mode=ro`, timeout 5, the pattern in `library_health/markers_db.py`), counts distinct files not missing from disk that have an `evidence_versions` row (`origin=''`) for a source of an `EXPENSIVE_KEYS` answer whose stored version is older than the current one (`stored % step < current` when `step` is set, else `stored < current`; a larger window part alone is not older) and whose type for that answer (credits for credit text, intro for season audio and its previous-season source) has no locked marker. Returns None when the file is missing or unreadable.
  - `PipelineContext.redo_older: bool = False`; `build_context(..., redo_older: bool = False)`.
  - `pipeline._answer_counts_as_current(ctx, rec, spec, source) -> bool` used everywhere the three comparisons use `!=` today. Rules: no stored version or `fetched_at` missing keeps today's behaviour; a different window part (`stored // step != current // step` when `spec.version_step`) never counts as current (user setting changed, re-read stays automatic); an older code part counts as current unless `ctx.redo_older or ctx.force`, and under `redo_older` unless every type the detector answers is locked for the file; a newer code part (rollback) counts as current.
  - `create_intro_credits_job(..., redo_older: bool = False)`; `POST /api/markers/jobs` accepts `redo_older`.

- [ ] **Step 1: Write failing tests** (fixtures: a `MarkerStore` on `tmp_path` seeded with a file, `evidence_versions` rows and markers, and a `PipelineContext` with fake detector specs; copy the setup of the existing `_detector_pending` tests in `tests/` — grep `_detector_pending` — rather than inventing one):
  - `test_normal_run_keeps_older_credit_text_answer`: stored credit text version `CREDITS_TEXT_VERSION - 1`, decided credits: `_detector_pending(...)` is False and `_stale_evidence(...)` is False, so the file does not go to a worker.
  - `test_redo_older_reads_only_stale_answer`: same file with `ctx.redo_older=True`: pending True; a second file whose stored version equals current: pending False.
  - `test_forced_run_still_reads_everything`: `ctx.force=True`, current-version answer: pending True (unchanged behaviour; this is what Inspector Re-detect relies on).
  - `test_credits_window_change_is_still_automatic`: stored `CREDITS_TEXT_VERSION + 600 * 1000` with the file's window now 300: normal run pending True. Review Focus 1.
  - `test_rolled_back_newer_answer_counts_as_current`.
  - `test_locked_type_is_not_redone`: credits marker locked, stale credit text answer, `redo_older=True`: pending False, and `count_files_with_older_answers` does not count the file.
  - `test_cheap_rechecks_stay_automatic`: an online parser answer from an older `PARSER_VERSIONS` value is still derived again on a normal run.
  - `test_count_files_with_older_answers`: three files (older credit text; older season audio; current) give 2; a file missing from disk is not counted; a missing db path gives None; a corrupt file gives None.
  - `test_create_job_and_retry_carry_redo_older`: `create_intro_credits_job(redo_older=True).config["redo_older"] is True`; the retry created by `job_runner` for a failed file has it too; `POST /api/markers/jobs {"redo_older": true}` creates a job with it.
  - `test_redetect_job_is_forced`: `submit_redetect(path)` job config has `force` True (pins that Inspector Re-detect redoes everything with the newest code).
- [ ] **Step 2:** Run the new file; expect FAIL.
- [ ] **Step 3:** Implement `_answer_counts_as_current` and replace the three `evidence_version(...) != spec.answer_version(...)` comparisons (`_answered_at_this_version` ~1366, `_answer_from_another_version` ~1591, `_detector_due` ~1599) with it; read every other use of `evidence_version` / `answer_version` in `pipeline.py` and leave the ones that are about writing a new answer or about the cheap sources. Check the carry-over read (`_content_read_by`, `ReadNow`) against a held older answer and keep its tests green.
- [ ] **Step 4:** Add `count_files_with_older_answers`, the `redo_older` plumbing (triggers, job_runner, API) and docstrings (Google style).
- [ ] **Step 5:** Run the new file and `pytest --no-cov -n 8 tests -k "markers or pipeline or detector or intro"`; expect PASS. Run `python -m media_preview_generator.markers.eval` only if the repo's markers_eval workflow requires it for pipeline changes (memory: CI goes red without it; find the command in `.github/workflows`), and confirm it is unchanged.
- [ ] **Step 6: Commit** `feat(markers): older credit text and season audio answers are kept until redo_older`.

---

### Task 3: Previews redo older

**Files:**
- Modify: `media_preview_generator/config/__init__.py:~152` (Config fields `redo_older: frozenset[str] = frozenset()`, `redo_previews_since: float | None = None`)
- Modify: `media_preview_generator/output/journal.py` (`write_meta` stamps `"results_version"`; new `outputs_older`)
- Modify: `media_preview_generator/processing/multi_server.py` (`_process_canonical_path_previews` freshness probe ~1989 and `process_canonical_path` ~2610)
- Modify: `media_preview_generator/web/routes/job_runner.py` (override loop ~975 translates `redo_older`; retry key list ~1820 carries it; `_CONFIG_ATTRIBUTE_OVERRIDES` unchanged)
- Modify: `media_preview_generator/web/routes/api_jobs.py` (`_ALLOWED_OVERRIDES` ~936 gains `"redo_older"`; `create_manual_job` ~994 accepts `redo_older`, a list of feature keys)
- Test: `tests/test_results_versions_previews.py`

**Interfaces:**
- Consumes: Task 1 `registry.PREVIEWS_VERSION`, `state.read_state`.
- Produces:
  - `journal.outputs_older(output_paths: Sequence[Path], *, content_addressed: bool, since_epoch: float | None, current_version: int) -> bool`. Content-addressed (Plex bundle): True when any output's mtime is earlier than `since_epoch - PLEX_MTIME_SKEW_S` (`PLEX_MTIME_SKEW_S = 300`, so a skewed share clock can never make a fresh output look old, Review Focus 5); False when `since_epoch` is None. Others (Emby, Jellyfin): True when any output's `.meta` has `results_version` (missing counts as 1) below `current_version`; an output with no readable `.meta` counts as version 1.
  - Job config key `redo_older: list[str]` of feature keys (`"previews"`, `"chapter_thumbnails"`; unknown keys dropped); Config gets `redo_older` as a frozenset and `redo_previews_since` = epoch of `state.read_state()["previews"].since` when `"previews"` is in scope.
  - In the freshness probe, an output that `outputs_older` flags when `"previews" in config.redo_older` sets the local `regenerate = True` for this file, exactly as Regenerate does (stale `.meta` cleared, frame cache skipped). The journal schema number stays 1.

- [ ] **Step 1: Write failing tests:**
  - `test_write_meta_records_results_version`: sidecar JSON has `results_version == PREVIEWS_VERSION` and `schema == 1`.
  - `test_outputs_older_sidecar_without_field_is_version_1`: with current 2 True, with current 1 False.
  - `test_outputs_older_plex_uses_mtime_and_skew`: mtime 10 min before `since` True; 1 min before False; mtime after False; `since_epoch=None` False.
  - `test_normal_job_skips_older_previews`: `process_canonical_path` with an old-mtime bundle and `redo_older=frozenset()` returns the usual skip, FFmpeg runner not called.
  - `test_redo_older_regenerates_only_older`: two files, one older one current, `redo_older={"previews"}`: the older one runs FFmpeg once, the current one is skipped.
  - `test_redo_scope_excludes_other_features`: `redo_older={"chapter_thumbnails"}` does not regenerate an older preview.
  - `test_redone_preview_is_not_older_again`: after the redo writes output, `outputs_older` is False for a Plex output with mtime now and for a sidecar with `results_version == current`.
  - `test_api_accepts_redo_older_and_drops_unknown`: `POST /api/jobs` with `config.redo_older=["previews","bogus"]` stores `["previews"]`; the manual endpoint too; the retry config built in `job_runner` carries it.
  - `test_forced_regenerate_unchanged`: `force_regenerate` still regenerates everything.
- [ ] **Step 2:** Run the file; expect FAIL.
- [ ] **Step 3:** Implement per the Interfaces block. At the probe, call `outputs_older` only when `"previews" in config.redo_older` and the output is otherwise fresh, using `adapter.content_addressed` for the mode. Do not add anything for worker nodes: they only run FFmpeg for work the master already decided (verified: no `force_generate`/`regenerate` travels in `media_preview_generator/nodes`).
- [ ] **Step 4:** Run the new file and `pytest --no-cov -n 8 tests -k "multi_server or journal or job_runner or api_jobs or dispatcher"`; expect PASS.
- [ ] **Step 5: Commit** `feat(previews): redo_older regenerates only previews made by an earlier version`.

---

### Task 4: Chapter thumbnails redo older

**Files:**
- Modify: `media_preview_generator/processing/chapters.py` (profile version at ~228; manifest comparisons at ~291, ~335, ~389, ~454; `chapter_work_needed` ~483)
- Modify: `media_preview_generator/processing/multi_server.py` (chapter half of `process_canonical_path` ~2766-2840)
- Test: `tests/test_results_versions_chapters.py`

**Interfaces:**
- Consumes: Task 3 `config.redo_older`; Task 1 `registry.CHAPTER_THUMBNAILS_VERSION`.
- Produces:
  - Plan profile `"version"` = `CHAPTER_THUMBNAILS_VERSION`. `_profile_matches(manifest_profile: object, plan_profile: dict) -> bool` compares every profile key except `"version"` (width, quality, tonemap still invalidate automatically); every `manifest.get("profile") != plan.profile` in the file uses it.
  - `chapters_older(plan: ChapterPlan) -> bool`: the manifest exists, its profile matches apart from `"version"`, and its stored `"version"` is below the plan's. False for no manifest, for chapters Plex made itself (`_shows_plex_images`), and for a manifest with `unsupported` or `failed`.
  - `chapter_work_needed(plan, *, regenerate=False, redo_older=False)`: also True when `redo_older and chapters_older(plan)`.
  - In `process_canonical_path`, per plan: `redo = regenerate or ("chapter_thumbnails" in config.redo_older and chapters_older(plan))` replaces `regenerate` for `chapter_work_needed` and `publish_chapters` of that plan only.

- [ ] **Step 1: Write failing tests** (build a manifest on `tmp_path`; reuse the helpers of the existing chapters tests, grep `chapter_work_needed` in `tests/`):
  - `test_older_version_manifest_is_fresh_for_a_normal_run`: manifest profile `version` 0 (or current minus 1 with the constant monkeypatched to 2): `_fresh_images` still returns the images and `chapter_work_needed(plan)` is False.
  - `test_changed_width_still_invalidates`: profile width differs: images not fresh.
  - `test_chapters_older_and_redo_flag`: older manifest: `chapter_work_needed(plan, redo_older=True)` True, `chapters_older` True; current manifest False.
  - `test_plex_made_chapters_never_older`: `_shows_plex_images` plan, no manifest: `chapters_older` False.
  - `test_redo_regenerates_only_older_plans`: two plans in `process_canonical_path` with `redo_older={"chapter_thumbnails"}`: `publish_chapters` called with `regenerate=True` for the older one only; the manifest it writes has the current version, so `chapters_older` is then False.
  - `test_previews_scope_does_not_redo_chapters`: `redo_older={"previews"}` leaves chapters alone.
  - `test_failed_manifest_is_not_redone`: manifest with `failed` text is not "older".
- [ ] **Step 2:** Run the file; expect FAIL.
- [ ] **Step 3:** Implement. `_write_manifest` already writes `plan.profile`, so redone manifests carry the new version.
- [ ] **Step 4:** Run the file and `pytest --no-cov -n 8 tests -k "chapter"`; expect PASS.
- [ ] **Step 5: Commit** `feat(chapters): redo_older regenerates only chapter thumbnails made by an earlier version`.

---

### Task 5: Loudness records its own results version and redoes older

**Files:**
- Create: `media_preview_generator/loudness/measured.py`
- Modify: `media_preview_generator/loudness/plex_db.py` (`write_stream` ~382)
- Modify: `media_preview_generator/loudness/job.py` (`LoudnessContext` ~127, `_needed` selection ~335, write loop ~630, `create_loudness_job` ~1205, retry ~1447, `run` where the context is built ~931)
- Modify: `media_preview_generator/web/routes/api_loudness.py` (body field `redo_older`)
- Test: `tests/test_results_versions_loudness.py`

**Interfaces:**
- Consumes: Task 1 `registry.LOUDNESS_VERSION`.
- Produces (`measured.py`, same store file and locking pattern as `silent.py`, table `measured_streams(part_hash, stream_index, codec, results_version INTEGER, recorded_at)`, primary key the first three):
  - `record(part_hash: str | None, stream_index: int, codec: str, version: int, path: str | None = None) -> bool`
  - `read_versions(path: str | None = None) -> dict[tuple[str, int, str], int] | None` (None when unreadable)
  - `count_older(version: int, path: str | None = None) -> int | None`
  - `plex_db.write_stream(..., replace_stored: bool = False)`: like `replace_silent` but replaces any existing loudness; refused on a non-local database as `replace_silent` is (`PublishError("A Plex database node can't replace stored loudness")`). `mark_item` and `_marked` stay as they are: an item stays marked with Plex's version string `"0.02"` while the app rewrites its streams.
  - `LoudnessContext.redo_older: bool = False`; `create_loudness_job(..., redo_older: bool = False)`, config key `"redo_older"`, carried by the retry; `POST /api/loudness/jobs` accepts `redo_older`.
- Decisions: only streams the app writes to a local Plex database are recorded (a remote database node can't be redone, so it is never "older"); the app never records streams Plex analysed or the app wrote before this release, so those are never redone.

- [ ] **Step 1: Write failing tests:**
  - `test_record_and_count_older`: record versions 1, 1, 2; `count_older(2)` is 2; unreadable path gives None.
  - `test_normal_job_does_not_remeasure_recorded_older_stream`: a stream with Plex loudness and a recorded version 1 while `LOUDNESS_VERSION` is monkeypatched to 2: `_needed` list is empty on a normal job.
  - `test_redo_older_remeasures_only_recorded_older`: `ctx.redo_older=True`: the recorded older stream is selected and written with `replace_stored=True`; a stream with no record (Plex's own or pre-release) and a stream recorded at the current version are not selected.
  - `test_write_records_current_version_after_local_write`: a normal measurement on a local db records `LOUDNESS_VERSION`; on a `RemoteLoudnessDb` nothing is recorded.
  - `test_replace_stored_refused_on_remote_database`.
  - `test_write_stream_replace_stored_keeps_other_fields_and_undo_log`: other `extra_data` fields kept, one undo record written (same expectations as the `replace_silent` test).
  - `test_item_stays_marked_after_redo`: `mark_item` returns False (already marked) and the item's `ln:loudnessAnalysisVersion` is still `"0.02"` (`ANALYSIS_VERSION` unchanged).
  - `test_create_job_retry_and_api_carry_redo_older`.
- [ ] **Step 2:** Run the file; expect FAIL.
- [ ] **Step 3:** Implement. In the stream selection (next to `_remeasure_silent`), add `_redo_older_stream(ctx, db, stream)`: `ctx.redo_older`, local database, and the recorded version for `(part_hash, index, codec)` is below `LOUDNESS_VERSION`; read the versions once per job like `silent_keys`. In the write loop pass `replace_stored=ctx.redo_older and recorded-older` alongside `replace_silent`, and record the version after a successful local write.
- [ ] **Step 4:** Run the file and `pytest --no-cov -n 8 tests -k "loudness"`; expect PASS.
- [ ] **Step 5: Commit** `feat(loudness): record the app's own results version and redo older streams on request`.

---

### Task 6: Settings schema v25 migration

**Files:**
- Modify: `media_preview_generator/upgrade.py` (`_CURRENT_SCHEMA_VERSION = 25`, gate ~613, new `_migrate_to_v25` after `_migrate_to_v24`, docstring list of versions)
- Test: `tests/test_upgrade.py` (new class `TestMigrateToV25`)

**Interfaces:**
- Consumes: Task 1 `registry`, `state` shape; Task 2 `markers.versions.count_files_with_older_answers`.
- Produces: `_migrate_to_v25(sm) -> list[str]` returning `[]`. It writes `results_versions` with every feature `seen` = `list(current_version(key))`, `since` = now, `offer` None, `redone` None, and sets `intro_credits.offer = "pending"` when the count is greater than 0. The markers db path is `os.path.join(get_config_dir(), "markers.db")` (never created by the migration). An entry already present is kept. A schema-24 file whose markers store is missing or unreadable gets no offer.

- [ ] **Step 1: Write failing tests:**
  - `test_existing_install_gets_current_versions_and_no_offers`: schema 24 settings with servers, no markers.db: `results_versions` has all four features, `offer` None for all.
  - `test_stale_markers_store_makes_intro_credits_pending`: a real `markers.db` (use `MarkerStore` on the test config dir) with an older credit text answer: `intro_credits.offer == "pending"`, others None.
  - `test_locked_only_stale_answers_do_not_offer`.
  - `test_fresh_install_has_nothing_pending`: no settings file, markers.db absent.
  - `test_migration_is_idempotent_and_keeps_existing_entry`.
  - `test_schema_version_is_25_and_no_migration_card`: after migrating, `_schema_version == 25` and `_pending_migration_notice` is not set by this step alone.
  - `test_downgrade_from_25_refused`: settings at 26 raise `SchemaDowngradeError` (existing behaviour with the new constant).
- [ ] **Step 2:** Run `pytest --no-cov -n 0 tests/test_upgrade.py -k V25`; expect FAIL.
- [ ] **Step 3:** Implement and add `if current < 25: _run(25, _migrate_to_v25)`.
- [ ] **Step 4:** Run `pytest --no-cov -n 8 tests/test_upgrade.py tests/test_settings*.py`; expect PASS (update any test asserting the schema number 24).
- [ ] **Step 5: Commit** `feat(upgrade): settings schema 25 seeds results versions`.

---

### Task 7: Report, actions and API

**Files:**
- Create: `media_preview_generator/results_versions/report.py`, `actions.py`
- Create: `media_preview_generator/web/routes/api_results_versions.py` (register like the other `api_*.py` route modules)
- Modify: `media_preview_generator/web/jobs.py` (`complete_job`: after the status change, outside the lock, mark redone)
- Modify: `media_preview_generator/web/routes/api_jobs.py` (public access to `_create_scan_job` is by import; do not rename it)
- Test: `tests/test_results_versions_api.py`

**Interfaces:**
- Consumes: Tasks 1 to 6.
- Produces:
  - `report.FeatureReport` dataclass: `key, label, improvement, enabled: bool, count: int | None, since: str | None, line: str, offer: str | None, show: bool`.
  - `report.build_report(key: str) -> FeatureReport` and `report.build_reports() -> list[FeatureReport]`. `enabled`: previews = any enabled server; chapter_thumbnails = any enabled Plex server with `output.chapter_thumbnails is True`; intro_credits = `markers.triggers.markers_enabled_anywhere()`; loudness = `loudness.settings.loudness_enabled_anywhere(configs)`. `count`: Intro & Credits via `count_files_with_older_answers`, loudness via `measured.count_older`, others None. `show` is True when `enabled`, state has an `offer` (any of pending, keep, redo), and: counted features have `count > 0`; previews and chapter_thumbnails have `redone` empty or earlier than `since`. An unreadable store gives `count=None` and `show=False`.
  - `actions.redo(key: str) -> list[str]` (job ids). Previews: `_create_scan_job` with `redo_older=["previews"]`; chapter_thumbnails: `["chapter_thumbnails"]`; priority low, all libraries. Intro & Credits: `create_intro_credits_job(source="results_versions", libraries=[], redo_older=True)`; loudness: `create_loudness_job(..., redo_older=True)`. All titled "Redo older <label lowercase>". Sets `offer="redo"` (`state.set_offer`) and puts `"results_versions_redo": key` in the job config. If a pending or running job with that marker for the same feature exists, returns its id instead (Review Focus 2). Raises `ValueError("<label> is turned off on every server")` when not `enabled`; unknown key raises `KeyError`.
  - `actions.keep(key: str) -> None`.
  - `web.jobs.complete_job`: when a job whose config has `results_versions_redo` ends COMPLETED with no error and no warning, call `state.mark_redone(feature)`; failed, cancelled or warning jobs do not (the offer stays "redo", the line stays).
  - Endpoints, all `@api_token_required`: `GET /api/results-versions` returns `{"features": [report rows as dicts with `count`, `since`, `line`, `offer`, `show`, `enabled`]}`; `POST /api/results-versions/<feature>/redo` returns 202 `{"job_ids": [...]}`, 404 for an unknown feature, 400 `{"error": "Couldn't start the redo: <label> is turned off on every server."}`; `POST /api/results-versions/<feature>/keep` returns 200 `{"ok": true}`.

- [ ] **Step 1: Write failing tests:**
  - `test_report_texts_and_show_rules` (parametrized over the four features, the exact lines from Global Constraints, dates formatted `7 Dec 2026`, thousands separator in counts).
  - `test_report_hidden_when_feature_off_or_no_chapter_thumbnails_server` (Review Focus 4).
  - `test_report_survives_unreadable_markers_db_and_loudness_db` (Review Focus 3).
  - `test_redo_starts_scoped_job_and_sets_offer` for each feature, asserting the job config scope (`redo_older`) and `results_versions_redo`.
  - `test_second_redo_returns_the_same_job` (Review Focus 2) and `test_redo_after_finished_job_starts_a_new_one`.
  - `test_redo_when_off_returns_400_with_message`, `test_unknown_feature_404`.
  - `test_keep_sets_offer`.
  - `test_complete_job_marks_redone_only_on_clean_completion` (completed, failed, cancelled, warning).
  - `test_endpoints_require_token`.
  - `test_results_versions_is_not_writable_through_save_settings`: `POST /api/settings` with a `results_versions` body leaves the state unchanged.
- [ ] **Step 2:** Run the file; expect FAIL.
- [ ] **Step 3:** Implement report, actions, endpoints and the `complete_job` hook.
- [ ] **Step 4:** Run the file and `pytest --no-cov -n 8 tests/test_job*.py tests/test_api*.py`; expect PASS.
- [ ] **Step 5: Commit** `feat: results versions report, redo and keep endpoints`.

---

### Task 8: The bell card and multi-button notifications

**Files:**
- Modify: `media_preview_generator/web/notifications.py` (`RESULTS_VERSIONS_ID = "results_versions"`, `_build_results_versions_notification`, registered in `_notification_sources` ~804)
- Modify: `media_preview_generator/web/routes/api_system.py` (`_is_known_notification_id` ~99: add the id; `dismiss_notification_session` ~133: for this id call `keep_all_pending()`)
- Modify: `media_preview_generator/web/static/js/notifications.js` (render `sections`)
- Test: `tests/test_notifications_results_versions.py`

**Interfaces:**
- Consumes: Task 7 `build_reports()`.
- Produces: one notification dict `{"id": "results_versions", "title": "This update improves results", "severity": "info", "body_html": "", "sections": [{"text": str, "buttons": [{"label": str, "post": str}]}], "permanent_dismissable": False}` present only while at least one report has `offer == "pending"` and `show`. Section text: `"{label}: {improvement}. {line}"` (the improvement part is left out when empty, with the sentence still reading well, e.g. "Previews: Previews made before 7 Dec 2026 use an earlier version." must not be produced: when `improvement` is empty the section is just `line`). Buttons: `{"label": "Redo them", "post": "/api/results-versions/<key>/redo"}` and `{"label": "Keep", "post": ".../keep"}`. JS: each section renders as a paragraph plus its buttons; a button click `fetch(post, {method: "POST"})`, then `loadNotifications()`; Redo shows `showToast("Job started", "Redo older <label> is on the Dashboard.", "info")`; an error calls `showFailure("start the redo", err)`. A `post` value is used only when it starts with `/api/` (single slash). The "Show details" link is not rendered when `body_html` is empty. The card's Dismiss button title reads "Same as Keep for every feature in this card". Dismissing sets every pending offer to "keep".

- [ ] **Step 1: Write failing tests:**
  - `test_card_absent_when_nothing_pending` and `test_card_lists_two_pending_features_with_both_buttons` (exact button labels, posts, section texts).
  - `test_card_goes_away_after_keep_and_after_redo`.
  - `test_session_dismiss_keeps_every_pending_feature`.
  - `test_permanent_dismiss_is_refused` (400, as for session-only cards).
  - `test_known_id_accepted_by_dismiss_route`.
  - `test_section_text_without_improvement_is_just_the_line`.
  - `test_card_strings_pass_prose_check` using the checker from `scripts/check_prose.py`.
- [ ] **Step 2:** Run the file; expect FAIL.
- [ ] **Step 3:** Implement backend, then `notifications.js` (existing DOM helpers; no inline HTML from server text: set `textContent`).
- [ ] **Step 4:** Run the file and `pytest --no-cov -n 8 tests/test_notifications*.py`; expect PASS.
- [ ] **Step 5: Commit** `feat: bell card offers to redo older results`.

---

### Task 9: Settings lines

**Files:**
- Create: `media_preview_generator/web/static/js/results_versions.js`
- Modify: `media_preview_generator/web/templates/settings.html` (three containers; load the script in the page's script block; locate anchors: under the **Thumbnails** heading ~184 for previews and chapter thumbnails, at the top of the Intro & Credits section ~350, beside the loudness setting ~77)
- Modify: `media_preview_generator/web/templates/servers.html` or `loudness_server_tab.js` only if the loudness line reads better on the per-server loudness tab; settings.html is the default home
- Test: `tests/e2e/test_results_versions.py` (written in Task 10; this task adds a template test in `tests/test_settings_template_results_versions.py`)

**Interfaces:**
- Consumes: Task 7 `GET /api/results-versions`, `POST .../redo`.
- Produces: containers `<div class="results-version-line" data-feature="previews|chapter_thumbnails|intro_credits|loudness" hidden></div>`; `results_versions.js` fetches the endpoint on load, fills each container with the row's `line` and a **Redo** button (`btn btn-sm btn-outline-secondary`, `id="resultsRedo-<feature>"`), un-hides it only where `show` is true, POSTs redo on click (button disabled while pending), then refetches; errors call `showFailure("start the redo", err)`.

- [ ] **Step 1: Write failing test:** rendering `/settings` contains one container per feature key with `hidden`, and the script tag.
- [ ] **Step 2:** Run it; expect FAIL.
- [ ] **Step 3:** Implement the template containers and the script. One sentence per container, no hint or tooltip repeating it (writing rule: one home per fact).
- [ ] **Step 4:** Run the test; expect PASS.
- [ ] **Step 5: Commit** `feat: settings lines for older results`.

---

### Task 10: End-to-end tests

**Files:**
- Create: `tests/e2e/test_results_versions.py` (follow `tests/e2e/test_journey_notifications_lifecycle.py` and `_mocks.py` for the page, token login and route mocks)

- [ ] **Step 1: Write the tests:**
  - `test_card_renders_two_features_with_buttons`: mock `/api/system/notifications` with the card (two sections); the bell lists both lines and four buttons labelled "Redo them" and "Keep".
  - `test_redo_posts_and_card_updates`: click "Redo them" on section one; the POST goes to `/api/results-versions/intro_credits/redo`, a toast appears, the list is refetched.
  - `test_keep_posts_and_clears_that_section`.
  - `test_dismiss_posts_session_dismiss_and_card_disappears`.
  - `test_settings_line_appears_and_redo_hides_it`: mock `GET /api/results-versions` with `show: true` for intro_credits only: its line and **Redo** button are visible and the others hidden; after the redo POST the refetch returns `show: false` and the line is hidden.
  - `test_non_api_post_target_is_ignored`: a button whose `post` is `//evil.example/x` renders no click handler that fetches.
- [ ] **Step 2:** Run `pytest -m e2e -n 0 --no-cov tests/e2e/test_results_versions.py`; fix the product code for any failure, then expect PASS.
- [ ] **Step 3: Commit** `test(e2e): results versions card and settings lines`.

---

### Task 11: User docs and prose

**Files:**
- Modify: the docs pages that own each feature (`docs/skip-intro-credits.md`, `docs/plex-preview-thumbnails-gpu.md`, `docs/plex-loudness-normalization.md`, and `docs/faq.md` for the single "After an upgrade" answer; confirm the right pages by reading them first)
- Regenerate: `docs/llms-full.txt`

- [ ] **Step 1:** Add, on the FAQ page, one short section "After an upgrade, will files be redone?" (task first: nothing is redone on its own; the bell card and each feature's settings line offer **Redo them** or **Keep**; **Check again** style single-file actions use the newest code). Link to it from the three feature pages with one sentence each; no setting keys, no history words.
- [ ] **Step 2:** Run `python scripts/check_prose.py`, `python scripts/generate_llms_full.py`, `python scripts/generate_llms_full.py --check` and `pytest --no-cov -n 0 tests/test_docs_site.py`; expect all to pass.
- [ ] **Step 3: Commit** `docs: older results after an upgrade`.

---

### Task 12: Whole-branch verification and Architecture Review

- [ ] **Step 1:** Run `ruff check . --fix && ruff format .`, then the full suite `pytest -n 8` (default excludes gpu and e2e) and `pytest -m e2e -n 8 --no-cov tests/e2e/test_results_versions.py tests/e2e/test_journey_notifications_lifecycle.py`. Expect 0 failures. Fix real failures in the owning task's files; do not bisect pollution (one full run, categorize, move on).
- [ ] **Step 2:** Dispatch the `Architecture Review` agent on `git diff origin/dev...HEAD` (settings schema and `upgrade.py`, job runner, Plex-adjacent writes, concurrency in `state.py`). Fix every HIGH finding and re-dispatch until none remain; discuss MED with the owner; log LOW in the final report.
- [ ] **Step 3: Commit** any fixes `fix: address architecture review of results versions`.

---

### Task 13: Lab proof

**Files:**
- Create: `docs/design/results-versions/proof.md` (evidence kept in the repo)

Follow `docs/design/lab-servers.md`: throwaway containers named `lab-results-*` on the lab host, media mounted `:ro` from a single season or movie folder, never the production Plex, remove everything when done.

- [ ] **Step 1:** Build image `plex-previews:lab-results-base` from the branch, run it on a new config volume against a throwaway Plex (and Emby or Jellyfin for sidecars). Run one job of each feature (previews with chapter thumbnails, Intro & Credits, loudness on a Plex that allows it) so every feature has results. Record the file counts.
- [ ] **Step 2:** Make a lab-only patch in a scratch directory (not committed) that bumps `PREVIEWS_VERSION`, `CHAPTER_THUMBNAILS_VERSION`, `LOUDNESS_VERSION` to 2 and `CREDITS_TEXT_VERSION` and `SEASON_AUDIO_VERSION` by 1, with a non-empty `improvement` for each; build `plex-previews:lab-results-bumped` and swap it onto the same config volume.
- [ ] **Step 3: Prove, and record command and output for each in `proof.md`:**
  - Normal jobs of every feature over the same files redo nothing (job logs show skips; FFmpeg and detectors not started; output mtimes unchanged).
  - The bell card appears with one section per enabled feature; the settings lines show; `GET /api/results-versions` counts match a direct sqlite count of `markers.db` / `loudness.db`.
  - Add one new file: it is made with the new version (sidecar `results_version` 2; new loudness record at 2).
  - Redo on each feature redoes only the older files (file counts and mtimes), a locked Intro & Credits file and Plex's own chapter images are untouched, and the line and card disappear.
  - Keep leaves everything; the line stays; Redo from the line works.
  - A Redo cancelled mid-way leaves the offer "redo" and the line visible.
  - Inspector Regenerate preview and Re-detect on one file redo it fully.
- [ ] **Step 4:** Remove every `lab-results-*` container, volume and image. Run `docker ps -a --filter name=lab-results` and expect no rows.
- [ ] **Step 5: Commit** `docs: results versions lab proof`.

---

## Self-review

- **Spec coverage:** registry (T1); older per feature, normal-run hold and `redo_older` (T2 I&C, T3 previews, T4 chapters, T5 loudness); Inspector Check again (T2 and T3 forced-run tests, nothing else needed: Inspector has Regenerate preview and Re-detect only, both forced); upgrade detection and migration (T1, T6); card (T7, T8); settings lines (T7, T9); API option carried through retries (T2 to T5); nodes (T3 note: nothing travels to nodes); proof (T10, T12, T13); Architecture Review (T12); writing rules and docs (T11, Global Constraints).
- **Types:** `Version = tuple[int, ...]`, `FeatureState.seen` is a `Version` in code and a JSON list in settings; `redo_older` is `list[str]` in job config, `frozenset[str]` on `Config`, `bool` for Intro & Credits and loudness jobs; `FeatureReport` fields match the endpoint rows and the card builder.
- **Proportion:** the plan states interfaces, values and test names; bodies are left to the implementer.
- **Execution:** T1 first; T2 to T5 touch different cores but T3 and T4 both edit `multi_server.py` and `job_runner.py`, so run T1 to T13 in order.
