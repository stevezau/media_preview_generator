# Credits sections: every credits section, starting at the first credit card (#449)

Status: approved by the owner 2026-12-03 ("do it all": design and the three decisions as proposed). Branch `stevezau/feature-credit-detection-is-incomplete`.
Evidence and scripts are local-only (real library paths): the `markers_eval` cache on the dev host.

## Start here

The app keeps one credits marker per file and starts it at the rolling credits. Plex keeps every stretch of on-screen
text as its own credits section. That makes the app worse than Plex on two things: films with a scene inside the
credits (#449: The Winter Soldier has three sections), and films whose credits open with designed title cards or names
over the last scenes (the app starts 1 to 5 minutes late on about 22% of the films it decides). Plex is worse than the
app on one thing: it marks any on-screen text as credits, so it often skips story (signs, scoreboards, lower thirds,
epilogue cards).

This design makes the app find every credits section, start each at its first credit card, and keep story out by
reading the words, which Plex can't. It turns "one marker per type" into "a list of spans per type" through the whole
stack, so the change is one concept applied everywhere, not a second credits concept bolted on.

## Intent

The owner's goal: the app's Intro & Credits must be the best and most reliable, better than Plex, with everything Plex
does and more. For credits that means:

- Every credits section is skippable, and a scene inside the credits (mid- or post-credits) is never skipped.
- The Skip credits button appears at the first credit card, including designed end titles and names shown over or
  beside the last scenes.
- Story is skipped less often than Plex skips it.
- It works with no Plex at all (Jellyfin, Emby), because it reads the file itself.

## How Plex does it (measured, not assumed)

Observed by running Plex's own scanner (`Plex Media Scanner -C`, PMS 1.43.6) under `strace` in a throwaway container,
and by scoring Plex's own frames with Plex's own model. Nothing was decompiled.

- FFmpeg job: `Plex Transcoder -skip_frame noref -ss <0.9 x duration> -i <file> -vf fps=0.5,scale=w=320:h=320:
  force_original_aspect_ratio=increase -f image2 thumb-%05d.jpeg`. Last 10% of the file only, one frame every 2 s.
- Model: `Scanners/Credits Detection/model_v1.pb` (96 MB, Feb 2023). It is EAST, a 2017 text-box detector (ResNet-50;
  `input_images` to `feature_fusion/Conv_7/Sigmoid` and `concat_3`), run through OpenCV DNN. It finds boxes and reads
  no words.
- Every stretch of frames with text becomes a section. Across 4,715 gaps between Plex sections on a production server, the shortest
  served gap is 16 s (about 12 s stored), the median 44 s. Some sections are 2 s long.
- Consequences: Plex can't see credits that start before the last 10%, and it can't tell credits from story text.

## Where the app stands today (measured on a production server, 2026-12-03)

- Plex found 2+ credits sections on 1,380 of 9,385 films (15%) and 2,804 of 80,257 episodes (3.5%).
- On films the app decided, its credits start is more than 30 s later than Plex's first section on 729 of 2,612 (28%);
  episodes 1,882 of 32,118 (6%).
- Frame checks (contact sheets, `issue449/sheets*`):
  - Plex's first section at least 60 s long and earlier than the app: Plex right on 13 of 14 (designed end titles,
    names over footage, credits beside clips). About 571 films and 1,062 episodes are in this group.
  - Plex's early section shorter than 60 s: story on 11 of 12 (scoreboards, lower thirds, signs, epilogue cards).
    Restoring Plex's sections blindly would mostly add wrong skips. That idea is dropped.
- The app's credits reader (`markers/credits/rule_j.py`) sees the missed titles but throws them away: on Big Hero 6,
  78 keyframes inside the missed window have text and 43 pass its credit-frame test, yet `coarse_start` keeps only the
  last run (`runs[-1]`). A bright frame needs 3+ boxes (`RuleParams.dense`), so name cards over footage rarely count.
- The Winter Soldier: the reader would answer 2:10:05 to 2:15:00; it never ran, because SkipDB (2:15:36) and Plex's
  last section agreed first, so the app published a 17 s marker at the very end.
- Why the harness said the app beat Plex: its truth is the **last** credits chapter (`tools/markers_eval/credits.py`),
  so Plex's correct earlier starts scored as early (wrong).

## Feasibility experiment: words tell credits from story

`issue449/ocr_windows.py` read 214 frames in 29 hand-labeled windows (15 credits that the app missed, 14 story text
Plex marked) with the app's own OCR path (`frames.read_text_at`, PP-OCRv5 Latin at 1280x720). Rule: a window is
credits when one frame has a credit role word or phrase (multilingual list in `issue449/score_words.py`), or two frames
show two or more name lines.

- Result: 28 of 29 right. All 14 story windows rejected (lower thirds, scoreboards, signs, logos, epilogue sentences).
- The miss: a Spanish film where OCR read "DIRECCIÓN" as "DIREGCIÓN" and "ESPECIAL" as "ESPEGIAL". Fuzzy matching
  (one edit) and a wider vocabulary fix it.
- Caveat: the vocabulary was written after seeing these windows. The real gate is a held-out truth set (Phase 0).

Second experiment (`issue449/keyframe_windows.py`, the app's own `find_credits` on the same files, 26 of 29 read):

- In 14 of 15 missed credits windows the keyframe pass already saw text. The exception is Rise of the Planet of the
  Apes: its 22 s of cards on black hold only 2 keyframes, neither with text. Keyframes alone can miss a short card
  section, so stretch finding needs a denser reading (below).
- Rule J's frame test also fires inside story windows (Top Gear 14 frames, Whakaari 13, Atropia 12): boxes alone can't
  tell credits from story; the words must.
- Time per file (CPU, 6 threads): median 33 s, worst 143 s.

Cost: the reader takes 45 to 90 s per 4K film on 6 CPU threads. It ran on 2,341 of 10,454 films and 54,200 of
121,028 episodes on a production server, because today it only runs when other sources leave credits undecided.

## Goals, non-goals, anti-goals

Goals:
1. Find every credits section in the file's ending, split where a story scene plays.
2. Start each section at its first credit card: role cards, cast name cards (also over or beside footage), cards on
   black, designed titles.
3. Keep story out: no section without credit words.
4. Carry several credits markers end to end: decision, storage, Plex and Jellyfin (all sections), Emby (one start),
   the editor, Inspector, Season view, job log, remote nodes.
5. Prove it: a section-level truth set and a gate against Plex.

Non-goals: several intros; non-Latin OCR (Latin model only, as today); changing Emby's plugin model (Emby has one
credits start per item).

Anti-goals (a failure even if it works): skipping story more often than Plex; a second credits concept beside
`MarkerType.CREDITS`; special cases per file or per library; locks or user edits lost in the migration.

## Approaches considered

1. **Spans per type, everywhere (chosen).** A type's answer becomes an ordered list of non-overlapping markers.
   `MarkerType` says how many a type may have (credits: many; the rest: one). Every layer handles a list. Largest
   change, one concept, reusable for any future multi-span type.
2. **One credits marker plus "extra sections" beside it.** A new table and field for extra sections, published only
   by Plex and Jellyfin. Smaller diff, but two concepts for one thing: every consumer must remember both, the editor
   edits them differently, and drift between them becomes a new bug class. Rejected as ad hoc.
3. **Better start only, still one marker.** Fix the late start, keep one span from first card to end. Skips mid-credits
   scenes (worse than Plex on The Winter Soldier), so it fails #449. Rejected.

## Design

### Concept: a type's answer is a list of spans

- `markers/models.py`: `MarkerType.max_spans` (credits: unlimited within a cap, see below; intro, recap, preview: 1).
  A helper `spans(markers)` validates an answer: same type, sorted by start, non-overlapping, within `max_spans`.
  Every producer of an answer goes through it, so the invariant has one home.
- `Marker` stays one span. "Runs to the end" stays derived (end within `FINAL_TOLERANCE_MS` of the duration), as the
  Plex writer already does with `_is_final`.
- `decide.TypeDecision.marker` becomes `markers: tuple[Marker, ...]` (empty means none). `proposed` stays one span (proposals come
  from the start rules, which run before the sections stage; builder's call). No
  compatibility property: every caller moves (listed in the plan).
- Cap: at most 8 credits spans per file (Plex's own maximum seen on a production server is 9, from noise; Jellyfin's plugin accepts
  64 segments). Measured on the truth set before it is fixed.

### Storage (`markers/store.py`, schema v4)

- `markers` primary key `(file_id, type, start_ms)`. `locked` stays per row and is written for all spans of a type
  together (a lock covers the type's whole answer).
- `decisions` stays one row per type and unchanged.
- `replaced_decisions` (carry over across a replaced file) keeps one row per type with its spans as JSON
  (`spans`, `[[start_ms, end_ms], ...]`) in place of `start_ms`/`end_ms` (builder's call: it is a per-type snapshot).
- Readers return `dict[MarkerType, tuple[Marker, ...]]`. `publish_state.markers_json` and `markers_hash` already hold
  lists and do not change.
- Migration through the existing path (`_MIGRATIONS`, `_backup_before_migrating`, one `BEGIN IMMEDIATE`): copy rows,
  rebuild tables, keep locks. Architecture Review required (schema change).

### Detection: the credits reader returns sections

All in `markers/credits/`, reusing what is there.

1. **Stretches.** Read the part of the tail before the roll at 0.5 fps (Plex's rate) through the existing decode path
   (`frames.decode_command` with `fps`, the same scaler and device), since keyframes can be 10 s apart and miss a
   short card section; the roll itself keeps its keyframe rows. Remove overlays (`rule_j.overlay_boxes`) and group
   frames with any text into stretches. A stretch breaks only on a **scene**: lit frames without text lasting at
   least `SCENE_MIN_S` (to calibrate; Plex's ~12 s splits too eagerly, its 2 s sections are noise). Dark textless
   frames never break a stretch (the rule J already follows, `credit_runs`).
2. **Words decide.** A new card classifier in `cards.py`, next to `is_prose`: `card_kind(lines) -> CREDIT | PROSE |
   OTHER`. CREDIT when the lines hold a credit role (multilingual vocabulary, matched with one edit of tolerance for
   OCR misreads) or name lines. Each stretch reads a few frames at full size (`frames.read_text_at`, the path
   `_past_prose` already uses). A stretch is a credits section when it holds at least one role card, or two name
   cards; name-only cards are joined to a neighbouring role card in the same stretch.
3. **Boundaries.** Each section's start and end are refined at 1 fps with the existing `refine_start` and `refine_end`
   (the roll's start walk and end walk), per section.
4. **The roll stays the anchor.** Rule J's run is still found as today, so nothing it gets right today is lost; the
   sections around it are added and its start can move to an earlier card of the same section.
5. **Result.** `CreditsTextResult.sections: tuple[Section, ...]` (start, end or None, and the words that proved it for
   the job log). `start_s`/`end_s` go away in favour of the sections. Each section becomes one `Candidate`
   (`Source.CREDITS_TEXT`); the evidence table already stores several candidates per source.
6. **Version and nodes.** `CREDITS_TEXT_VERSION` 9 to 10 (every stored answer is asked again). The remote worker's
   `credits.find` result changes shape, so `NODE_PROTOCOL` 1 to 2; the app refuses an older node with its existing
   message. Worker nodes run the app's own image, so they upgrade with the app. The Plex database node
   (`marker-agent`) is not affected: its write format is already a list.
7. **Constants.** `SCENE_MIN_S`, the span cap and the vocabulary are set on the development half of the truth set
   and reported with their numbers; no constant is tuned on the held-out half.

### When the reader runs

Today it runs only when other sources leave credits undecided (`pipeline._should_run`). Sections and the true first
card can only come from reading the file, so the rule becomes: **every credits answer is read once by the credits
reader**, unless the user locked it. It is cached per file and version like today, so this is a one-time catch-up
spread over the normal jobs, on the workers the user configured (GPU workers on GPU, CPU workers on CPU). Cost to
state in the release notes: about a minute per film on CPU, less on GPU and for episodes.

### Decision: sources set the start, the reader sets the sections

`markers/decide.py` keeps its rules for the start (chapters, agreement, online, rule 7) with three changes, then adds
one final stage.

- Final stage `_credit_sections(decision, candidates, ctx)`, run after the existing post-decision rules (where
  `_shorten_to_server_markers` runs today): when the reader gave sections, the answer is those sections; the section
  that overlaps the decided start keeps the decided start unless the reader's own section starts earlier on a credit
  card (the reader is the only source that read this file's words). Sections before and after it stay. With no
  sections, the answer is the decided span, as today.
- Chapters: several credits chapters become several candidates already; the choice of the **last** credits chapter
  (`_chapter_choice_key`) is revisited against the new truth set, never changed blind.
- Rule 7 (a server's later start shortens ours) never moves a start past a section the reader proved with words.
- Agreement with a server's **last** section no longer counts as agreeing on the start when that server has earlier
  sections (The Winter Soldier case).

Precise rules for that stage (calls made in this design, checked by the gate):

- **Earlier start.** The reader may move the start earlier only inside one section: contiguous credit cards with no
  scene between them and the decided start, proven by at least one role card. No distance cap beyond the existing
  earliest-credits floor (`earliest_credits_start_ms`). This replaces chapters and online starts alike, because they
  don't read this file's frames; the existing "credit text over chapter" path (`TEXT_OVER_CHAPTER_REASON`) is where it
  lives.
- **Decided start inside a scene the reader saw** (lit frames with no text between two sections): the decided start
  is dropped and the reader's sections stand. A start the reader can't place (after its last section, or where it read
  nothing) stays as its own span.
- **No sections** (no credits text found, non-Latin credits read at low confidence, reader failed): the answer is the
  decided span, exactly as today. Such files keep today's single marker.
- **Locks.** A locked type is the user's answer, all of its spans, and is never re-decided (as today). The editor
  saves the whole list and locks it. The v4 migration turns each existing locked marker into a one-span locked answer.
  The reader does not run for a type the user locked.
- **Sources.** Source readers already return one candidate per span (`sources/server_markers.py`: Plex and Jellyfin
  give every section; Emby gives one credits start). The "last section" rule applies to any server that gave several.
  Once the reader has read the file, the start rules see each server's first section, plus any later section that
  agrees with the reader's roll (the reader read credit words there, so that is agreement on the roll). A later
  section agreeing only with an online start is dropped.
- **A server's later sections.** After the sections stage, the best-ranked server's credits sections that start after
  the answer's last span are added, each credited to that server: end cards after a post-credits scene, the rest of a
  roll a scene split. On the truth set 8 of 9 such sections were credits.

New reason wording for the job log and Inspector names the sections and the words, for example "credits: 3 sections
from credit text (Directed by, Cast)". Anything parsing reasons (`shortened_by`, `took_start_from_text`) is kept in
step.

### Publishing

- Plex (local database and the Plex database node): already writes one taggings row and one `pv:credits` entry per
  marker, with `final` only on the one reaching the end (`plex_db._stored_row`, `_part_payload`); a test already
  covers several credits (`test_plex_db_publisher.py::test_several_credits_...`). `agreed_across_versions` takes
  sibling versions' answers as lists. The node's wire format is already a list; no node change for writing.
- Jellyfin: the plugin stores a list (cap 64) and its segment provider emits every stored segment; Jellyfin's
  `MediaSegmentManager` keeps several segments of one type. The web client (jellyfin-web
  `apps/legacy/features/playback/utils/mediaSegments.ts` `findCurrentSegment`, `mediaSegmentManager.ts`) walks the
  whole list and prompts or skips each segment, seeking to its end (no end: next item). It ignores segments under 3 s
  for prompts. Other clients (Android TV, Roku, Swiftfin) are checked in the lab in Phase 3.
- Emby: one `CreditsStart` per item. It gets the first section's start, as today. `projection_note` says Emby shows
  one credits start.

### Editor, Inspector, API, job log

- API: `POST /api/markers/item/markers` accepts several credits entries (validated by the same `spans` helper; today
  it rejects a repeated type). `GET` returns each type's list.
- Editor (`static/js/inspector.js`): credits becomes a list of sections with add and remove; the last may run to the
  end. **UX checkpoint**: mockup and wording to the owner before building.
- Inspector timeline and Season view draw every section. Job log lines list each section.

### Measuring: truth set and gate (`tools/markers_eval`)

- Truth format: per file, every credits section `[[start, end or null], ...]` plus a note, by frame check.
- Selection: about 150 files from a production server: where the app and Plex disagree by more than 30 s (stratified by the groups
  above), where Plex has several sections, and a random slice where they agree. Split into a development half (for
  tuning the vocabulary and `SCENE_MIN_S`) and a held-out half (for the gate only).
- Adjudication: contact sheets (`issue449/sheets.py`) for every disagreement, labelled by the builder; the owner
  spot-checks a sample of 20. Truth files stay local-only like every existing set (`$MARKERS_EVAL_EVIDENCE`, real
  paths); the scripts that build and judge them move into `tools/markers_eval/` with tests.
- Verdicts per file: start (useful, early, late, missed, as `judge_credits` today) and per section: found, missed,
  story section (time of story skipped).
- Gate on the held-out half, films and episodes separately, with the existing gate's style (no tolerance): app useful
  starts at least Plex's; app files with story skipped at most Plex's; app sections found at least Plex's; no
  regression on files the app gets right today (per file, on the whole truth set; the old 80, 205,
  Accused and I Survived truth files are no longer on disk, so their series are sampled first). A failing check is reported as measured, never
  tuned away on the held-out half.
- The harness gains a `sections` mode beside the existing rows; `judge_credits` stays for the scalar rows.

## Phases (each its own PR to `dev`, each green on its own)

0. Truth set and harness `sections` mode. No product change. Produces the baseline numbers for app and Plex.
1. Spans data model end to end with behaviour unchanged (still one credits span): models, store v4 migration, decide,
   pipeline, publishers, API, Inspector, job log, carry over, reconcile. Architecture Review (schema).
2. Reader sections and the card classifier, the run rule, the decision stage, the version and node protocol bumps.
   Gate on the held-out truth set before merge. Architecture Review (worker concurrency, node protocol).
3. Editor for several sections (after the mockup checkpoint). Jellyfin client check in the lab.
4. Ship: PR, CI, production server, live audit (sweep the live database for the groups above), node release with the app release.

## Risks and how they are handled

- Vocabulary overfits the 29 windows: tuning on the development half, gate on the held-out half.
- Non-Latin credits: read as low-confidence and dropped (as today); those files keep today's behaviour.
- Documentary lower thirds with role words ("Executive Producer" under an interviewee): a section needs its credit
  frames in a stretch that is not interleaved with long lit footage; measured on the truth set, and the documentary
  files on a production server are in the selection.
- Reading every file costs worker time once: stated in the release notes; the catch-up runs at the jobs' normal
  priority.
- The 0.5 fps reading decodes every frame of up to 15 minutes (Plex does the same on CPU: about 4 minutes for a 4K
  film on 10 threads). Measured per worker type in Phase 2 before the run rule ships; if CPU cost is too high, the
  dense reading is limited to the window between the first keyframe with text and the roll.
- Schema migration: existing backup path, Architecture Review, a migration test from a v3 database with locks.

## Owner decisions (2026-12-03)

1. Names shown over the final scenes count as credits. Epilogue sentences and dedications stay story.
2. Every credits answer is read once by the credits reader (one-time catch-up), unless the user locked it.
3. Emby gets the first section's start (Emby has only `CreditsStart`, no credits end, so it can't keep a mid-credits
   scene; unchanged behaviour).

## Results

### Baseline (Phase 0, app at 5.2.x rules, detector version 9)

Useful starts on the 150-file truth set (`credits-sections`, default setting), app vs Plex:

| Half | Films app / Plex | Episodes app / Plex | Film sections missed app / Plex |
|------|------------------|---------------------|---------------------------------|
| dev  | 17 / 16          | 33 / 21             | 6 / 0                           |
| held | 12 / 21          | 33 / 19             | 10 / 1                          |

Plex is often early (story text: epilogue cards, signs) and the app is often late on films (designed end titles,
credits over footage). The held half fails the films gate today.

### Client check (Phase 3, 2026-12-03)

Throwaway Jellyfin 10.11.11 and Emby 4.10.2.0 with this repo's plugins, a 150 s clip, two credits spans (90–120 s,
130–150 s):

- Jellyfin: the plugin stored both; `/MediaSegments/{id}` returned two Outro segments; the web client showed
  "Skip Outro" at each segment and nothing between them.
- Emby: the publisher sends the first start only; the item's chapters show one `CreditsStart` at 90 s.

Android TV, Roku and Swiftfin were not checked.

### Owner decisions (later, 2026-12-03)

- Editor mockup approved (sections list, Remove, "Add a credits section").
- Publish first: a file whose credits other sources already decide publishes at the check stage; the reader's read
  re-decides and republishes only when the markers change.
- Node protocol stays 1: a worker node must already run the app's own version and build, and a Plex database node
  never answers credits.

### Tuned build on files never tuned on (truth v2 held, 72 files, 2026-12-03)

72 fresh files (31 films, 41 episodes) labelled after tuning ended. Today's app (PR #485 code) vs this branch vs
Plex, default setting ("medium"):

| | Films today / new / Plex | Episodes today / new / Plex |
|---|---|---|
| Useful starts | 21 / 24 / 18 | 33 / 35 / 16 |
| Files that skip story | 0 / 1 / 7 | 2 / 3 / 19 |
| Credits sections found | 30 / 32 / 36 | 38 / 42 / 40 |

"Strict" ("high"): useful starts films 14 / 18 / 18, episodes 19 / 20 / 16; sections found stay below Plex.

Files worse than today's app (2): Death Inc. (start now useful, a 7.6 s first section before the credits), Spider-Man
Far From Home (Plex's section after the credits, kept by the later-sections rule, is a post-credits scene: 24.6 s).
Films where Plex finds more sections: Ikkis, Hitman Agent 47, Spider-Man Far From Home, The Super Mario Galaxy Movie
(a first credits section over footage before the main roll).

Gate: passes useful starts and story files for both kinds and both settings, and sections found for episodes on the
default setting. Fails sections found for films (32 vs 36) and on the strict setting.

The tuning files (150, now "dev"): default setting films useful 22 and 21 vs Plex 14 and 21, story files 1 and 3 vs 12
and 6, sections found 38 and 37 vs 39 and 41; 0 files worse than today.

Reader time per file with the sections step (10 files, box busy), median: GPU films 43 s (14 s without), GPU episodes
26 s (13 s), CPU films 60 s (15 s), CPU episodes 51 s (17 s); slowest 160 s, under the 240 s limit.

Truth bias: strips start at min(Plex, app) minus a margin, so credits before both answers are invisible to the truth.

### Server sections checked by words (2026-12-04)

Learned from how Plex finds credits: it marks every stretch of end text, so it finds name-only sections but also marks
story. The reader now reads each part of a server's credits sections that its own sections don't cover (every 3 s, up
to 20 frames, 60 s for all of them) and keeps a part only when its words prove credits, from its first role or billing
card to its last card. A part going on from a reader section joins it when most of its frames are credit cards.

Final proof on 74 fresh files never tuned on (truth v3 held, `fresh2_*`), default setting, app / Plex:

| | Films | Episodes |
|---|---|---|
| Useful starts | 22 / 18 | 38 / 16 |
| Files that skip story | 3 / 8 | 3 / 21 |
| Credits sections found | 37 / 36 | 45 / 39 |

Against PR #485's code on the same files: 15 better, 4 worse (Ever After and
Gilgo Beach: a 5 s story section from the reader; The Simpsons S23: a found section counted as story, under half inside
the truth's 4.7 s; Rocky Horror: start 15 s early on a cast card, one more section found). Not tuned on.

Tuning files (222, truth v3 dev, after four truth starts corrected from frames: Spider-Man, Mission Raniganj,
Jordan Jensen, The Good Wife): films useful 50 and 27 vs Plex 36 and 19, sections found 79 and 35 vs 80 and 36, story
files 3 and 1 vs 18 and 7; episodes useful 72 and 36 vs 40 and 16, found 86 and 43 vs 86 and 40, story 7 and 2 vs 38
and 19. Films Plex finds one more section in: I Can Only Imagine 2 (the end title card), Ikkis (actor names beside the
real soldiers' photos), Theres Still Tomorrow (a 3 s director card between an epilogue and a dedication).

Time: the server-section check took a median 11.6 s on the 55 fresh files that had a part to read, at most 52 s.

Review fixes (same harness results on both halves): the servers' markers are read before the credit text on a file's
first read, whatever the source order (they came after it by default, so the app never had sections to check); a check
cut short by the 60 s limit or a failed read doesn't count the sections as read, so a "nothing found" is read again; a
part going on from a reader section starts at its first card even when that card names no role; names of everyday
words in capitals ("JACK BLACK") are names again (the everyday-word rule is kept for billing cards only); a sentence
word blocks a role only in lower case ("Directed by Will Gluck" is a credit).

Plex-only sections on the tuning files (2026-12-04): Theres Still Tomorrow fixed (a title and a dedication after the
director card stay in the section; it had ended a step after the card, 3 s, and the decision dropped it as too short);
"CO-STARRING", "INTRODUCING" and "SPECIAL APPEARANCES" are role words. Left by the owner's choice: cards under 10 s
before an epilogue or a scene (a film's title, "The End"), which save a viewer nothing. Counting only sections of 10 s
or more, sections found app / Plex: tuning films 113 / 113 of 115, episodes 129 / 125 of 134; fresh films 36 / 34 of 37,
episodes 44 / 39 of 46. Ikkis' first section (actor names beside the real soldiers' names, between epilogue captions)
is still missed.

Earlier try, dropped: a title card from the file name proving a section (show titles appear inside episodes, OCR splits
titles: 3 files worse, the target not found). Done again below, for films only and spacing ignored.

### Cast lists and title cards; fresh3 proof (2026-12-04)

Two more server-section rules, to leave no section Plex finds that the app misses on the tuning files:
- Two cards listing characters beside their actors prove a part ("LT COL HANUT SINGH" over "RAHUL DEV"): a titled
  character line (rank, Dr, Detective...) and about as many plain name lines, no sentence word, not all everyday words
  ("MAJOR LEAGUE BASEBALL" is no character). Fixes Ikkis.
- A film's own title card in a part nothing else proves is kept: its words, letters and digits only, equal the title
  before the year, brace, bracket or " - " in the file or folder name. From the card to a step past it when story
  follows, else to the server's end. Films only (Nations Dumbest shows its title mid-episode; Animal's title card runs
  on into the credits, which first cut its server section short). Fixes I Can Only Imagine 2 and 12 Mighty Orphans.

Tuning files after both: films useful 81 vs Plex 55, found 117 vs 116, story files 4 vs 25; episodes 109 vs 56,
129 vs 126, 9 vs 57. Fresh2 unchanged (22/18, 37/36, 3/8; 38/16, 45/39, 3/21).

Fresh3: 74 new files (seed 4493, none in an earlier sample), labelled from sheets and strips, 5 settled by hand
(`fresh3_labels/manual.json`); One Piece S21E148 has no credits and is left out (73 scored). App / Plex: films useful
29 / 18, found 41 / 40 of 42, story files 2 / 10 (story time 244 s / 1194 s); episodes useful 37 / 19, found 44 / 41
of 44, story files 1 / 17 (183 s / 1319 s). The two rules above change no fresh3 file. Fresh3 is now spent.

Image model, tried and dropped: CLIP ViT-B/32 and SigLIP 2 frame embeddings with a logistic head, trained on the
labelled strip frames, tell a credits frame from a story frame 95% of the time on fresh2. On the parts of Plex's
sections the words leave unproven (234 parts), a vote high enough to keep the credits parts keeps 1 story part for
every 3 credits parts, and Ikkis scores 0.56. Grey frames and the 89 MB int8 model do worse than colour fp32 (350 MB).
Not worth the image size or the story sections.

### Chinese, Japanese and Korean credits (2026-12-04)

The Latin model reads CJK credit cards as nothing, so Plex kept sections the app missed on Korean dramas and anime (It's
Okay to Not Be Okay, Dr. STONE). PP-OCRv5's Chinese/Japanese (`ch_PP-OCRv5_rec_mobile.onnx`, 16.6 MB) and Korean
(`korean_PP-OCRv5_rec_mobile.onnx`, 13.5 MB) recognition models, same repository and tag as the Latin one, pinned by
size and sha256, ship in the image. A line the Latin model reads below 0.9 is read again by both; the surest reading at
0.8 or more holding a Han, kana or Hangul character is kept. `credit_words.CJK_ROLE_WORDS` (Japanese, Chinese, Korean
staff roles) count as roles on a line holding CJK text; substring match, since OCR joins role and name ("作画監督辻雅俊")
and roles sit inside longer titles ("특별출연").

Reliability: the models are optional. A file that isn't its pin is left out (the rest still reads); a WebGPU session
that fails for them reads them on the CPU while the GPU keeps detection and Latin; the ready line's `scripts` names
either, and the parent logs it. The GPU self-test also compares each script model's reading of the test cards with the
CPU's. Proven on the NVIDIA Quadro P5000 here and the Intel UHD 770 on plex (both stay on the GPU, self-test passes).
Nodes without the files (Windows, macOS) read Latin only. Memory: +57 MB per helper with both models loaded.

Time: 10 files on CPU, Latin only vs with the script models, 758 s vs 764 s (median file 58 s vs 56 s, same sections).
One CPU line read is about 21 ms Latin, 25 ms each script model; only unsure lines pay it.

Results, default setting, app / Plex (useful starts, sections found, files with a story section):
- Tuning files: films 82 / 54, 118 / 116, 4 / 25; episodes 110 / 56, 131 / 126, 9 / 57.
- Fresh2 ("held"): films 22 / 18, 37 / 36, 3 / 8; episodes 40 / 16, 46 / 39, 4 / 21.
- Fresh3: films 29 / 18, 41 / 40, 2 / 10; episodes 38 / 19, 44 / 41, 1 / 17.

Changed files: It's Okay (both sections found), Dr. STONE S04 on both sets (found, useful; on fresh2 an 18 s next-episode
preview after the credits counts as story, Plex's section there is the same), Twenty Five Twenty One and My Happy
Marriage (late to useful), Yu-Gi-Oh! The Dark Side of Dimensions. Yu-Gi-Oh's truth was settled from 1 fps frames: staff
credits over the epilogue montage 7414-7494 s (原作 高橋和希 ... 監督 桑原智), story 7496-7606 s, then the roll; the label
had only the roll (the labellers read no Japanese). The app finds it, Plex doesn't. Backup:
`sections_truth_v3.json.pre-yugioh`; `issue449/rescore.py` re-judges a run against the current truth.

Fresh2 and fresh3 are spent samples here (Dr. STONE motivated the change), so these numbers show no harm rather than
fresh proof. Left as Plex-only: SpongeBob x2 (credits at 47% of a two-story file, before the earliest-start cap, owner's
choice), Wild Cards (3 s) and Ms. President (9 s) cards under 10 s (owner's choice).
