# Test suite audit, 2026-12-13

Profiling, CI history and a file-by-file audit of the suite, and what the cleanup PR did with it. Findings below are the
audit's; "Left for later" lists what the PR deliberately did not do.

## Measured

- Unit suite locally, `-n 8`: 2m53s wall, 27,563 tests, 1,101 s summed test time (call 760, setup 215, teardown 43).
- Collection: ~40 s per process, before any test runs. Imports ~6 s; the rest is pytest building 27.6k items and
  fixture closures (getfixtureinfo ~14 s; 32 autouse fixtures). Every xdist worker and every CI shard pays it.
- Coverage overhead: ~0. Local run reported 0.00% coverage and failed the gate (cause: coverage `omit = ["*/tests/*"]` matched every file in a checkout folder named `tests`; fixed).
- e2e locally `-n 8`: 4m53s, 1,431 items, 1 failure (test_navbar_menus.py::TestDesktopHover short-trip, settings; not rerun).
- 157 tests over 1 s = 26% of test time. Top files: markers/credits/test_textdet_helper.py 69 s, markers/test_plex_db_publisher.py 42 s,
  nodes/test_client.py 40 s, test_claude_hooks.py 39 s, markers/test_job_runner.py 36 s, markers/test_pipeline.py 35 s,
  test_processing_chapters.py 34 s, markers/credits/test_frames.py 29 s, nodes/test_node_wsgi.py 23 s.
- Per-test create_app costs ~37 ms (test_routes.py setup 17.7 s / 484 tests), not 0.6 s. Worth sharing, not the main cost.

## CI (400 ci.yml runs, 10-24 to 12-13)

- Median run 7.2 min (late Oct) to 7.6 min (Dec). e2e is the critical path in 311/312 runs (slowest shard ~6.3-6.6 min + merge 26 s).
- Unit shard ~5 min, tracks test count: ~23k to ~27.5k tests (+20%) for ~+15% time. Not on the critical path.
- The slow runs people notice: 12% of runs take ~11 min, caused by queue waits (median 188 s vs 5 s) on busy PR days.
  Each push starts 7 test jobs plus docker, CodeQL, docs-check.
- docs-check ran the same Jekyll build a unit shard already ran (now only the `typecheck + tooling` job builds it on a PR).
- Setup ~45-50 s per unit job, ~40 s per e2e job; caches all hit. 12-02 commit 8c982ff9 added ~10 s apt to e2e.
- Shards balanced by count before this PR; time gap ~54-71 s but which shard is slowest is random (noise).

## Speed fixes, ranked (as found; see "Done" and "Left for later" at the end)

1. e2e `backend_real_app` (tests/e2e/conftest.py:468) boots a Flask subprocess per test, ~3 s x ~60 tests: share it per module
   for the settings round-trip tests (~45-60 s off the critical path per shard).
2. Cut collection: fewer autouse fixtures (merge the three create_app neutralisers; darwin-only fixtures only on darwin;
   session-scope network guard and Vulkan patch), and shrink giant parametrize grids (markers/test_decide.py ~1,870-cell
   TestDecisionMatrix -> ~300; info_icon_markup 139 items for 3 checks; keyframe_probe range(1,61)).
3. Move repo-tooling tests to their own job/marker (~500 tests, ~8k lines, several minutes of test time): test_claude_hooks,
   test_ai_review, test_ai_workflow_policy, test_issue_bot, test_review_paths, test_docs_* (incl. 4 extra Jekyll builds in
   test_docs_discoverability), test_docs_workflow (actionlint via docker), Dockerfile text tests, check_prose, readmes,
   workflow-YAML tests, tests/markers_eval (tests tools/markers_eval, not the app), test_site_*.
4. Real waits to shrink by monkeypatching limits: nodes/test_client.py:215-420 socket deadlines, nodes/test_node_wsgi.py
   subprocesses + sleep(0.5)x15, markers/credits/test_frames.py and test_textdet_helper.py sleeps, audio/test_fingerprint.py
   pause tests, test_full_scan_multi_server.py:2522/2529/2617 sleep(1.7) vs 1.5 s poller, test_plex_remote.py:700-775,
   test_processing_frame_cache.py:137 sleep(1.1) -> os.utime, test_probe.py:390 sleep-60 scripts.
5. Shared app fixture: ~1,500 tests build their own app; ~25 files copy `app`/`flask_app`/`_reset_singletons`. Hoist to conftest.
6. CI: drop docs-check's duplicate Jekyll build; consider fewer test jobs per push to ease queueing; pytest-split by duration (small).

## Pointless or redundant tests (as found; implementers kept some after checking, e.g. test_werkzeug_host_header.py guards the #196 pin)

Estimated removable ~18k of 317k lines (~6%), plus ~8k lines of tooling tests to move. Highlights:

- Dead app code with tests (verified no callers): web/recent_added_scanner.py + tests/test_recent_added_scanner.py;
  plex_client.get_media_items_by_paths / get_library_sections / filter_duplicate_locations / _detect_path_prefix_mismatches
  and ~1,150 lines of test_plex_client.py (keep TestMismatchCoveredByMappings).
- Possibly dead: test_scheduler.py TestRetiredCheckServersSchedules / TestDailyCheckServers (verify).
- Whole files to delete: test_windows_compatibility.py, test_server_modal_parity.py, test_site_urls.py,
  test_werkzeug_host_header.py, test_oauth_routes.py (dup of test_routes.py), markers/test_emby_credits_end.py (merge 2 asserts),
  markers/test_online_sources_live.py, nodes/test_macos_workflows.py, nodes/test_macos_strings.py, nodes/test_node_client.py,
  voice/test_node_version.py, markers_eval/test_sections_sample.py, integration/test_e2e_setup_gate_non_plex.py,
  integration/test_e2e_timing_budgets.py, test_inspector_job_events.py (source grep), test_gpu_ci.py (merge).
- Re-implementations of app logic inside tests: markers/test_decide.py _ref_decide + TestMatchesReference (~850 lines),
  markers FakePlexItems (test_pipeline.py:5014-5242 duplicates test_publisher_contract.py), quiet_hours_ownership loops.
- Tautologies / mock echoes: test_logging_config.py:80-170, markers/test_job_runner.py call-order + StartAsync, test_publisher_factory.py,
  test_servers_base.py dataclass/ABC tests, TestMediaInfoImport, test_worker.py attr read-backs, voice/test_kind_plumbing.py.
- Source-grep of JS/HTML/py: test_static_app_js.py (~230 lines), test_retry_chain_tooltip_branching.py, nodes/test_macos_update.py:1-145.
- Parametrize clusters: GPU detection lspci/nvidia-smi/hwaccel (~450 lines), the three vendor server files (~550),
  webhook router per-vendor copies (~300), journeys/test_journey_start_job_async_branches.py (~1,000), integration vendor files
  (~900), DV5 tests in test_media_processing.py (~400), store failure-identity tests across markers store files.
- integration/: never runs on normal pushes; 3 files need no live server (setup_gate_non_plex, settings_persistence, webhook_shapes).

## Done in the cleanup PR

- `tooling` marker: repo-tooling tests leave the unit shards and run in the CI `typecheck + tooling` job on every PR (no extra runner).
- conftest: autouse fixtures merged, darwin-only fixtures only on darwin, network guard at import, Vulkan patch per session,
  dead helpers removed, VCR scrubbers moved to tests/helpers/vcr_scrub.py (tested in tests/test_vcr_scrub.py).
- Coverage reading 0% locally: `omit = ["*/tests/*"]` matched every file when the checkout folder is named `tests`.
- Dead code removed: web/recent_added_scanner.py and the unused plex_client functions, with their tests.
- e2e: shared per-module backend (`shared_backend_app`) for tests that don't need a fresh process; navbar hover flake fixed
  by freezing Playwright's clock.
- Slow waits shortened across nodes, credits text, fingerprint, frames and full-scan tests; test_processing_chapters.py no
  longer spawns a real seek-index subprocess per publish.
- Decision matrix and reference checks in markers/test_decide.py cut to one cell per behaviour group and one seed.

- Round 2: every e2e test shares one backend per module (`/api/__test/reset` takes a settings body and resets the job
  manager, scheduler callback, webhook debounce, notifications); 48 test files share one Flask app per module
  (`SHARED_FLASK_APP = True`, tests/module_app.py); e2e shards split by stored durations with pytest-split
  (`.test_durations_e2e`; unit splits by count); the dispatcher's progress throttle is `PROGRESS_EMIT_INTERVAL_S`;
  server, webhook router, DV5 and journey tests consolidated; integration connection tests run per vendor from one file.
- Local after round 2: unit 1m53s (was 2m53s), e2e 3m38s at `-n 8` (was 4m53s).

## Left for later

- Integration emby_visible/plex_visible and the multi/three-server files still repeat each other; proving a merge needs
  the real-vendor job.
- Runner queueing on busy PR days is unchanged: each push still starts the unit and e2e shards.
