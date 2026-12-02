# AI-slop cleanup plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan
> task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** every word a user reads (README, docs site, app UI, API/job/notification text, GitHub/Docker Hub/Unraid
text) is clean, specific and short, and CI stops new dashes and padding words from coming back.

**Architecture:** one writing-rules file with a glossary, one prose checker in the CI lint job, then a rewrite per
surface from the findings files, then a lost-facts pass and a complete line-by-line read of every extracted string.

**Tech stack:** Python 3.11+ (AST for string extraction), Jinja templates, vanilla JS, Jekyll docs site, pytest,
Playwright e2e.

**Spec:** the owner's request (2026-12-02) plus the Shortlist precedent:
`/home/data/workspace/shortlist/.claude/docs/plans/ai-slop-cleanup.md`. Research and findings:
`.claude/docs/local/slop-review/` (gitignored): `research.md`, `rubric.md`, and ten `review-*.md` files, each
listing `path:line | severity | category | quote | fix` plus duplicated explanations, glossary candidates, wrong
facts, must-keep facts, matched strings and server writes.

Work happens in this worktree on branch `stevezau/cockle` (not the main checkout). Commits and pushes go to that
branch; branch CI runs the full suite; the owner merges to `dev` when it is green.

## What we found

About 1,130 findings. Severity A = first five minutes, a wrong fact, or text written into a media server.

- Repo, Docker Hub, Unraid, plugins, release notes (`review-repo.md`): A 18, B 60, C 61.
- Docs landing + 8 SEO pages + site data/CSS (`review-site-landing.md`): A 19, B 115, C 43.
- `docs/guides.md` (`review-docs-guides.md`): A 6, B 52, C 21.
- `docs/reference.md` (`review-docs-reference.md`): A 2, B 17, C 16, plus 14 history blocks.
- getting-started, faq, multi-server, remote-nodes, previews-readiness (`review-docs-other.md`): A 14, B 148, C 45.
- App templates (`review-app-templates.md`): A 16, B 76, C 103.
- App JS: app.js + servers.js (`review-app-js-1.md`) ~47; the other 23 files (`review-app-js-2.md`) A 5, B 78, C 53.
- Backend web/API/servers/config (`review-backend-web.md`): A 6, B 31, C 24.
- Backend jobs/processing/markers/gpu (`review-backend-processing.md`): A 6, B 31, C 14.

The README, Docker Hub page and the 5.2.x release notes are already fairly plain. The slop is in the docs and the
app's help text, in this order of cost to the reader:

1. **The same sentence at three levels.** App hints repeat their tooltip, which repeats the info panel (~45 cases;
   "Master switch for all incoming webhooks" three times in a row; the `?delay=` rule in five places). In the docs,
   10 topics live on 3-5 pages each (Plex "Never" setting, `:rw` vs `:ro`, no GPU on Windows/macOS in ~10 places,
   Dolby Vision Profile 5 in 5). `faq.md` repeats `_data/faq.yml` word for word.
2. **Internals and history.** Function and table names (`TrickplayManager.RefreshTrickplayDataInternal`,
   `item_publish_state`, `server_id_filter`), "strategy 2c", issue numbers in the Unraid template and release
   notes (which the in-app "What's new" popup shows), "used to"/"no longer", own-server measurements ("NVIDIA TITAN
   RTX" log samples, "typically a 10-30x speedup"). About 40% of `guides.md` Intro & Credits is design spec.
3. **Pointers to places that don't exist.** ~30 backend strings say "Settings → Plex", "Path mappings", "Media
   Servers"; those are Servers → Edit server tabs. Templates name "New Job button", "Run scan now", "Settings → Web
   Authentication", "Reprocess"; JS points to an "Activity Log". The guide's wizard step names don't match the
   wizard.
4. **Errors in many shapes.** "Failed to X" (~30), "Could not X" (~14), "Couldn't X" (~38), a bare "Error" toast
   title (30+), raw `HTTP 502` or `String(e)` as the body, "Unknown error". One failure, five wordings ("Plex not
   configured" has 9). Twenty backend errors end with "Other files in the queue will keep processing".
5. **Formatting.** ~1,000 em/en dashes in user text (446 in Python string literals alone), `**What it does:**`
   lead-ins on every readiness card (65 in `servers/*.py`) and every `previews-readiness.md` section, Title Case
   toasts, uppercase micro-labels, `💡`/`✅` in messages.
6. **Reassurance and corrective framing.** "You can change everything later" five times in the wizard, "no way to
   accidentally destroy data", "Both choices are fine", "This is deliberate", "not X" (~25 in reference alone).
7. **One thing, many names.** See the glossary below.

### Wrong facts found (fixed in the phase that owns the file)

- `config/validation.py:60-80` tells users to set `PLEX_URL` env vars; settings live in `settings.json` now.
- `docs/reference.md:1114`: says only `/api/health` and `/api/setup/status` skip auth. Five more answer without a
  token (`GET /api/auth/status`, `POST /api/auth/logout`, `GET /api/system/notifications`,
  `GET /api/system/timezone`, `GET /api/system/vulkan`). Docs get corrected; **whether those routes should need a
  token is a security question for the owner, not part of this plan.**
- `reference.md` endpoint index misses 8 routes; settings table misses `gpu_threads`/`ffmpeg_threads`;
  `thumbnail_quality` "(2 = highest)" contradicts "lower = better"; "alphabetical order" sort doesn't exist.
- Frame interval default: code 10 s (`settings_manager.py:585`), wizard pre-fills 2 (`setup.html:450`), Unraid
  seeds 5 (`media-preview-generator.xml:90`). Docs will describe each honestly. **Which value new installs should
  get is a behaviour change for the owner, not part of this plan.**
- `ca_profile.xml` lists VideoToolbox (not possible in Docker on macOS). `CONTRIBUTING.md` says schema v23 (it's
  24) and describes an old release process. Stale example tags `:3.7.5`, `3.5.0`.
- `getting-started.md` headline `docker run` includes `--device /dev/dri` and `/etc/localtime`, which fail on
  Windows/macOS/NAS; the same page says to omit them 270 lines later.
- `multi-server.md:206` Jellyfin "10.9 onwards" (code needs 10.10); `:369` "Settings → Retry policy" moved;
  `guides.md` "Needs your check" list was removed; Inspector states list misses two; no mention of
  `AUTH_METHOD=proxy` in the auth section.
- `sonarr-radarr-preview-thumbnails.md:143` delay range 10-300 is only the slider; runtime takes 1-3600.
- `plex_webhook_panel.js:258` "Activity Log on the Automation page" doesn't exist.
- `index.md:3` title says Skip Intro, omits credits; `404.html` promises a search box it doesn't have.

### Things that must not change (from the reviews)

- **Server writes** are protocol tokens only: Plex marker tags `intro`/`credits` and `pv:*` keys, Emby
  `IntroStart`/`IntroEnd`/`CreditsStart` and chapter names `Intro`/`Intro End`/`Credits`, Jellyfin segment types
  and provider name `Media Preview Bridge`, plugin names (matched to detect installs), file and folder names. None
  is slop. Leave all of them.
- **Stored strings** (31 in processing, 22 in web): decision reasons in `markers.db` matched by `startswith`
  (`decide.py`, `job_log.py`), `STALE_SERVER_MARKERS_DETAIL`, `VERSIONS_WAITING` (`LIKE` prefix), Library Health
  failure reasons compared with `==`, `NO_DECODER_SUMMARY`, job names with `Retry: `/`Verify: ` prefixes, settings
  migration notices in `settings.json`, job error text. Rewording any of these keeps the old wording accepted by
  every matcher (a tuple of old + new, or a normaliser at read time), with a test that an old stored row still
  matches.
- **Parsed formats**: the `LEVEL - ` prefix on job log lines (coloured by regex in `job_modal.js`), the Jellyfin
  delete-confirmation phrase, the Plex webhook path, `"Authentication"` checked by `includes()` in `app.js`.

## Rules every fix follows

These become `.claude/rules/writing.md` in Task 1. They are Shortlist's rules, adapted:

- Say what to do or what happens first. Mechanism after, under its own heading, or nowhere.
- One home per fact. Everywhere else links to it. In the app: label, then at most one of hint / tooltip / info
  panel, never the same sentence in two.
- No history, issue/PR numbers, function/table/column names, setting keys in prose (keys are fine in reference
  tables and config examples), or measurements from our own hardware. History moves to
  `.claude/docs/history-from-user-docs/`.
- Plain statements. No "not X, it's Y", "X rather than Y", "this is deliberate", "this is normal".
- No em or en dashes as punctuation. No padding words. No `**Label:**` on every bullet. No emoji as decoration.
  Sentence-case headings, toasts and buttons.
- Point only at places that exist, by their exact on-screen name.
- Errors: what failed, the reason, what to do. One shape: `Couldn't <verb> <thing>: <reason>`; toast title is the
  action ("Couldn't save schedule"), never bare "Error". No "Unknown error"; say what is known.
- A rewrite keeps every fact the reader relies on: limits, defaults, version requirements, warnings, how to undo.
- Reassure once, on the control where someone would worry.

## Glossary (proposed; owner signs off)

- **preview**: the scrubbing images this app makes. One image in it is a **thumbnail** (so "thumbnail interval"
  stays). **BIF** only when naming the Plex/Emby file; **trickplay** only when naming Jellyfin's feature. Not
  scrubber images, scrubber previews, preview frames, preview bundles, tiles.
- **chapter thumbnails**: the Plex chapter images feature. Not chapter images, chapter references.
- **Intro & Credits**: the feature. **markers**: what it writes. Not skip markers, "Find markers".
- **loudness analysis**: the feature. Not Normalize Loudness, Plex loudness.
- **server**: a Plex, Emby or Jellyfin server; the page is **Servers**. "Media server" once per page at most.
  Not vendor, sibling server, destination, owner.
- **this app**: the app talking about itself. Not we, our, ours, the container. Product name
  **Media Preview Generator** in titles only.
- **job**: one unit of work on the Dashboard. Not run, sweep, pass, batch, chain, tick. **Scan** means only
  Plex's own library scan and the **Recently added scan**.
- **worker**: one slot that processes one file at a time. **worker group**: a set of workers and their settings.
- **node**: another machine. Two kinds: **worker node** and **Plex database node**. Not remote node, marker agent,
  helper, agent.
- **Pause schedule** and **Pause all**. Not quiet hours, global pause.
- **access token**: the token that signs in to this app (the wizard's word). Not API token, authentication token,
  passphrase. **webhook secret** stays separate.
- **Sign in / Sign out**. Not Login, Logout, Log out.
- **Plex config folder**. Not Plex data folder, Plex Media Server data folder.
- **frame cache**: the cross-server frame reuse feature. Not smart caching, frame reuse.
- **Pending**: a job waiting to start. Not queued, waiting, unfinished.
- **Check again**: every re-check button. Not Re-probe, Re-check, Refresh (Refresh only reloads data).
- Docs links in the app go to mediapreviewgenerator.dev, not GitHub.

## Decisions (owner, 2026-12-02)

1. Em dashes: none anywhere users read, Python string literals included. CI fails on any. A lone `—` placeholder
   stays allowed; a stored legacy string carries a `prose-ok` comment.
2. Release notes: rewrite all 98 past GitHub release bodies to the new format (Task 11), and the release skill
   uses it for future releases.
3. Code comments, docstrings, `.claude/` and commit messages: out of scope.
4. Approved: move history out of the user docs (to `.claude/docs/history-from-user-docs/`), merge the one SEO page
   with a redirect, the glossary as proposed. Not approved: cutting the TheIntroDB "without the site's written
   permission" line; it stays.

## Global constraints

- Never change a server write (list above). Never change a stored or parsed string without keeping the old one
  matched (rule above).
- Tests that assert copy are updated to the new copy in the same commit. A test is never loosened to pass; where a
  test matches a whole sentence it may switch to a role/label query, with the same strength.
- Local runs: scoped tests only, `--no-cov`, at most 8 workers (shared box). Full suite on branch CI.
- `ruff check` and `ruff format` on touched Python. After any `docs/` edit: `python scripts/generate_llms_full.py`.
- Conventional Commits, one commit per surface, ending with the attribution line.

## Review focus

1. A reworded backend reason that is stored in SQLite: old rows must still match after the change (test per
   reworded constant).
2. A JS `includes()`/regex on backend text: changing the Python side without the JS side silently breaks a badge
   or a retry button.
3. A lost fact: a limit, default, version floor or undo step present before a rewrite and absent after.
4. A UI pointer renamed on one side only: a label changed in a template while docs, JS toasts or backend errors
   still name the old one.
5. A merged SEO page whose old URL 404s, or a docs-site test that pins the old URL.

---

### Task 1: Rules, glossary and the prose checker in CI

**Files:**
- Create: `.claude/rules/writing.md` (rules + glossary above, under 70 lines, scoped like Shortlist's)
- Create: `scripts/check_prose.py`, `tests/test_check_prose.py`
- Modify: `.claude/CLAUDE.md` (point at writing.md), `.claude/rules/docs.md` (point at writing.md),
  `.claude/skills/release/` (release-note format: one user-facing line per change, issue link at the end, no
  `@`/measurements/dashes; keep the "Before you upgrade" section), `.github/workflows/ci.yml` lint job (new step
  `python scripts/check_prose.py` after ruff)
- Create: `.claude/docs/history-from-user-docs/` (filled by later tasks)

**Interfaces:**
- Produces: `check(path: Path) -> list[str]` returning `"<line>: dash used as punctuation"` /
  `"<line>: padding word '<w>'"`; `main(argv: list[str]) -> int` (1 on any problem).

- [ ] Port Shortlist's `check_prose.py`. Default globs: `README.md`, `CONTRIBUTING.md`, `DOCKERHUB_README.md`,
  `unraid-templates/*.xml`, `emby-plugin/README.md`, `jellyfin-plugin/README.md`, `nodes/**/README.md`,
  `docs/*.md`, `docs/guides/*.md`, `docs/_includes/*.html`, `docs/_layouts/*.html`, `docs/_data/*.yml`,
  `docs/llms.txt`, `docs/404.html`, `media_preview_generator/web/templates/*.html`,
  `media_preview_generator/web/static/js/*.js`, `media_preview_generator/**/*.py`. Not `docs/design/`,
  `docs/README.md` (maintainer page), `docs/llms-full.txt` (generated from checked files).
- [ ] HTML: blank `{# #}`, `<!-- -->`, `<style>` blocks; JS: Shortlist's comment stripper. Python: check only
  string literals that are not docstrings (AST), reported at the literal's line. Keep the lone-dash placeholder
  allowance (`"—"`, `<td>—</td>`).
- [ ] Tests (port all six from Shortlist, plus): `test_python_docstrings_and_comments_are_ignored`,
  `test_python_string_literal_is_flagged`, `test_jinja_and_html_comments_are_ignored`,
  `test_default_set_excludes_design_docs`.
- [ ] Run `pytest --no-cov -n 0 tests/test_check_prose.py`: pass. Run `python scripts/check_prose.py | tail -1`:
  record the baseline count in the commit message (it fails until Task 9; branch CI is red on lint until then).
- [ ] Commit `chore: writing rules for user-facing text, checked in CI`.

### Task 2: Front door

**Files:** `README.md`, `DOCKERHUB_README.md`, `CONTRIBUTING.md`, `unraid-templates/*`, `emby-plugin/README.md`,
`jellyfin-plugin/README.md`, `jellyfin-plugin/manifest.template.json`, `nodes/README.md`,
`nodes/windows/README.md` + user strings in `nodes/windows/*.ps1`/`plex_db_node.py`, `.github/ISSUE_TEMPLATE/*`,
`.github/PULL_REQUEST_TEMPLATE.md`. Findings: `review-repo.md`.

- [ ] Write one canonical pitch (two sentences) in README; Docker Hub and Unraid Overview copy it exactly; repo
  description is its first sentence. Fix every wrong fact in `review-repo.md` (VideoToolbox, interval default
  wording, schema version, release process, stale tags, Unraid feature list, GPU list, Jellyfin version floor in
  one place). Drop issue numbers from the Unraid template. One NVIDIA `--gpus all` warning, not three.
- [ ] Plugin C# user strings (log prefix spelled one way, errors with a next step, no .NET class names). These
  ship only with a plugin release; the owner decides when.
- [ ] Check: `python scripts/check_prose.py <files>` clean; `pytest --no-cov -n 0 tests/test_docs_*.py -k readme`
  (whichever pin README text); `dotnet build` not needed for string-only C# changes (plugins-ci builds them).
- [ ] Commit `docs: plain README, Docker Hub, Unraid and plugin text`.
- [ ] After merge to `dev` only: `gh repo edit --description` with the new first sentence (owner confirms).

### Task 3: First run in the app

**Files:** `templates/login.html`, `setup.html`, `index.html`, `base.html`, `logout.html` and the JS they call
(`plex-auth.js`, `stepper.js`, setup/dashboard parts of `app.js`). Findings: `review-app-templates.md` (A rows),
`review-app-js-1.md`.

- [ ] "You can change everything later" once in the wizard. Wizard step names match the progress bar. Nav
  `Logout` → `Sign out`. Glossary terms. Hints that repeat their label go; hint/tooltip/info panel never repeat
  each other.
- [ ] Add one JS helper in `app.js`, `showFailure(action: string, err: unknown): void`, that toasts title
  `Couldn't <action>` and body = backend `error`/`message`, else `"The app didn't answer. Check the Logs page."`.
  Use it in the first-run files; Task 4 uses it everywhere else.
- [ ] Grep `tests/` (incl. `tests/e2e/`) for every changed string; update assertions in the same commit.
- [ ] Check: `pytest --no-cov -n 0` on the touched page tests; `pytest -m e2e -n 8 --no-cov -k "setup or login or
  dashboard"`.
- [ ] Commit `fix(ui): plain first-run copy and one failure-toast shape`.

### Task 4: The rest of the app UI

**Files:** all other `templates/*.html`, all other `static/js/*.js`, CSS for visual items. Findings:
`review-app-templates.md`, `review-app-js-1.md`, `review-app-js-2.md`. Split into implementer groups: (a) servers
+ `_server_connection_form` + `servers.js` + `plex_webhook_panel.js` + `markers_server_tab.js` +
`loudness_server_tab.js`; (b) settings + automation partials + `schedules.js` + `schedule_modal.js` +
`worker_groups.js` + `gpu_config_panel.js`; (c) job modals + `job_modal.js` + `newmanual_jobs.js` + rest of
`app.js`; (d) inspector, library health, logs, nodes, webhook activity + their JS.

- [ ] Every error through `showFailure` or the inline form error (not both). Toasts sentence case. Every pointer
  names a real place. Inspector speaks as "this app", not "we/ours"; ALL-CAPS labels become sentence case.
- [ ] Visual items ride along: uppercase micro-labels, glassmorphism on 3 elements, emoji as icons.
- [ ] JS regexes/`includes` on backend text (`MARKERS_ROUTINE_MESSAGE`, "Waiting to start", "Chapter thumbnails
  for", "running or pending", `Registered` badge, `startsWith('Retry: ')`): unchanged unless Task 5 changes both
  sides together.
- [ ] Check per group: touched pytest files + `pytest -m e2e -n 8 --no-cov -k <page>`;
  `tests/test_copy_density.py`.
- [ ] Commit per group `fix(ui): ...`.

### Task 5: Backend text

**Files:** `web/routes/*.py`, `web/webhooks.py`, `web/notifications.py`, `upgrade.py`, `config/validation.py`,
`servers/{plex,emby,jellyfin,_embyish}.py` readiness cards, `jobs/`, `processing/`, `markers/` (readiness,
outcomes, job_log, publishers' capability text), `gpu/`, `plex_client.py`, `output/plex_bundle.py`. Findings:
`review-backend-web.md`, `review-backend-processing.md`.

- [ ] One wording per failure group (server not found, client can't be created, Plex not configured, path outside
  media root, SSL/timeout/connect). Settings pointers name the real tab ("Servers → Edit server → Path mappings").
  Drop the stock tails ("Other files in the queue will keep processing", "CPU fallback still works", "No action
  needed") except where the reader would otherwise worry. Readiness cards: no `**What it does:**` template; one
  sentence on what it does, one on what to set.
- [ ] Stored strings: for each reworded constant, keep the old text in its matcher and add
  `test_<name>_still_matches_rows_written_before_the_rewrite`. Don't reword `decide.py` reasons that `job_log.py`
  parses unless both sides move together.
- [ ] Remove the `env var` advice in `config/validation.py` (settings live in the UI) and the `chmod 755` advice
  (say to check PUID/PGID).
- [ ] Check: `pytest --no-cov -n 8` on every test file that greps a changed string; `ruff check`; `mypy` on
  touched modules.
- [ ] Architecture Review (touches webhook handlers and auth messages): dispatch, block on HIGH.
- [ ] Commit `fix: plain backend messages; old stored reasons still match`.

### Task 6: Docs guides and reference

**Files:** `docs/guides.md`, `docs/reference.md`, `docs/getting-started.md`, `docs/faq.md`, `docs/multi-server.md`,
`docs/remote-nodes.md`, `docs/guides/previews-readiness.md`. Findings: `review-docs-guides.md`,
`review-docs-reference.md`, `review-docs-other.md`.

- [ ] Each "History to move out" range moves verbatim to `.claude/docs/history-from-user-docs/<page>.md`.
- [ ] One owner page per duplicated explanation (from the reviews' "Duplicated explanations" lists); the rest link.
  `faq.md` keeps only what `_data/faq.yml` lacks, or the yml becomes the single source.
- [ ] Guides task first: getting-started's headline `docker run` is the portable one, with `/dev/dri` and
  `localtime` as Linux additions; inline the token command; Docker first in prerequisites. Intro & Credits section
  becomes steps + a short "How it works"; the 70-row error table and log walkthrough move to reference.
- [ ] Reference: dense tables, no essays; add the 8 missing routes and 2 settings; fix the auth sentence; one
  `{id}` style.
- [ ] Fix every wrong fact listed in the three findings files.
- [ ] Check: `python scripts/generate_llms_full.py`; `pytest --no-cov -n 0 tests/test_docs_*.py tests/test_llms_full.py`.
- [ ] Commit per page group `docs: ...`.

### Task 7: Landing, SEO pages and site CSS

**Files:** `docs/index.md`, `how-to.md`, `comparison.md`, `credits.md`, `404.html`, the 8 SEO pages,
`docs/_data/*.yml`, `_includes/*.html`, `_layouts/*.html`, `_config.yml`, `llms.txt`, `docs/assets/**/*.css`,
`docs/Gemfile` (+ lock). Findings: `review-site-landing.md`.

- [ ] If decision 4 approves the merge: add `jekyll-redirect-from` to `Gemfile` and `_config.yml` plugins;
  fold `plex-preview-thumbnails-slow.md` into `plex-preview-thumbnails-gpu.md` (title keeps "Plex",
  `tests/test_docs_site.py:531`), `redirect_from: [/plex-preview-thumbnails-slow/]`; update nav, `how-to.md`,
  `comparison.md:17`, `faq.yml:9`, `llms.txt`, `LEGACY_PATHS` in the docs-site test. Check GoatCounter for which
  URL gets more visits first; keep that URL.
- [ ] Opening paragraphs stop restating the `description` that `doc.html:118` already prints. Repeated blocks
  (Docker only, Windows/macOS GPU limit) link to their owner. One product name.
- [ ] Visual: eyebrow labels only where they add information; stats band without the count-up; drop centred-
  everything on the landing page.
- [ ] Check: `pytest --no-cov -n 0 tests/test_docs_site.py tests/test_docs_links.py tests/test_docs_discoverability.py`.
- [ ] Commit `docs(site): ...`.

### Task 8: Lost-facts pass

- [ ] For each commit of Tasks 2-7, a fresh reviewer gets only the diff and this instruction: list every fact
  (number, limit, default, version, warning, permission, undo step, path, name of a real control) present in a
  removed line and absent from the result (including its new owner page). Output `file:line | fact | where it
  went (or LOST)`.
- [ ] Put every LOST fact back in the right place. Commit `docs: restore facts the rewrite dropped`.

### Task 9: Complete read

- [ ] `scripts/extract_user_strings.py` (local, under `.claude/docs/local/`, not shipped): Python via AST (non-
  docstring string literals and f-string parts in `media_preview_generator/`), JS via a real parser (`esprima`
  Python package, or Node + `acorn` if it fails on our syntax), templates via `html.parser` text nodes and
  `title`/`placeholder`/`aria-label`/`alt`/`data-bs-*` attributes, Markdown/YAML/XML by line. Output
  `file:line | text`, chunked into ~400-line files.
- [ ] One reader per chunk reads every line against `writing.md` and fixes in place (or lists fixes for strings
  with matchers). No sampling: each reader reports the first and last line it read and its line count.
- [ ] `python scripts/check_prose.py` exits 0. Commit `fix: last pass over every user-visible string`.

### Task 10: Regenerate and ship the branch

- [ ] `bash scripts/regen_readme_screenshots.sh` (tour + nodes screenshots in `docs/images/`).
- [ ] `python scripts/generate_llms_full.py --check` passes.
- [ ] Push the branch; branch CI green (lint now includes the prose check). Report to the owner; owner merges.

### Task 11: Past release notes

- [ ] Back up every body: `gh release view <tag> --json name,body` for all 98 into
  `.claude/docs/local/release-notes/original/<tag>.json`.
- [ ] Rewrite each body (and title where it is sloppy) to the "Release notes" format in `writing.md`. Keep every
  user-facing fact: upgrade steps, breaking changes, version requirements, plugin version pairings, links.
  Issue numbers become links at line ends, not prose.
- [ ] Lost-facts check per body (original vs rewrite), then `python scripts/check_prose.py` on each draft.
- [ ] Apply with `gh release edit <tag> --notes-file <draft>` (and `--title` when changed). Never touch tags or
  assets.
