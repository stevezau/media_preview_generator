# #449 credits sections: handoff (2026-12-03)

Start here after a `/clear`. Design: `design.md` (same folder). Owner decisions so far: build every phase, publish-first
OK, editor mockup OK, "keep tuning" until the gate is met (2026-12-03). No release, version bump or tag without the
owner saying "release". The owner merges PRs ("merge it").

## Branches

- PR #485 (`stevezau/feature-credit-detection-is-incomplete`, main worktree): Phase 0 harness + Phase 1 spans model.
  Open, waiting on the owner's "merge it". Local commit 3addd5e7 (truth builder: open credits before a gap go to review)
  may not be pushed yet: `git status` / `git log origin/...` to check.
- PR 2 (`stevezau/credits-sections-pr2`, worktree `/home/data/.cache/markers_eval/issue449/wt-integ`): reader sections,
  decide stage, publish-first, editor, all tuning fixes. Not pushed, no PR yet. Full suite last passed at 9 fixes ago
  (23,855 passed); markers tests pass at head (29155ca8). Rerun the full suite before pushing.
- `wt-phase2`: old, superseded by wt-integ. Do not use.

## Tuning fixes on wt-integ (each with tests)

758c0e20 harness feeds decide one candidate per section; 699bbe73 OCR read cache in the harness; 32b6d98e names alone
never prove a section; 4b84acfc a server's later section agreeing with the roll counts; a9c18fc1 everyday words are not
misread roles ("STARTING"); 67a3a940 a scene after the roll doesn't cut it short; 73855802 start never walks back onto an
epilogue sentence; fe8d9edc fuzzy role match only on lines of 5 words or fewer ("REPORTÓ"); 9ac6c4d6 roll start moves
back only to a role card more than 5 s before it; b335e7ee a form of bare codes is no credit card; 29155ca8 keep the
best server's credits sections after the answer's last span (8 of 9 were credits).

## Measurements (local-only evidence, `/home/data/.cache/markers_eval/issue449/`)

Truth v2: `/home/data/.cache/markers_eval/evidence/credits/sections_truth_v2.json` = the first 150-file sample (now all
"dev", used for tuning) + 72 fresh files ("held", never tuned on; built from `fresh_sample.tsv`, `fresh_labels/`,
5 settled by hand in `fresh_labels/manual.json`; Making a Murderer S01E01 has no credits and Nowhere to Run decodes
black, both left out). Plex baseline file was extended for the fresh files (backup `.pre-fresh`).

Tuning data at head (p8, default "medium" row, app vs Plex):
- old dev half: films useful 22 vs 14, episodes 34 vs 21; story files 1 vs 12, 4 vs 19; sections found 38 vs 39,
  41 vs 42; 0 files worse than today's app.
- old held half: films 21 vs 21, episodes 34 vs 19; story files 3 vs 6, 3 vs 19; sections found 37 vs 41, 43 vs 44;
  0 files worse.
- "high" row films stay below Plex (12 vs 14, 13 vs 21), as at baseline.
- Sections-found misses left: a lone title card, cast names with no role word, Korean/Chinese text, mid-file credits
  (SpongeBob), files the reader answers nothing for.

Timing (10 files, box busy): median per file without/with sections: GPU films 14/43 s, GPU episodes 13/26 s, CPU films
15/60 s, CPU episodes 17/51 s; slowest 160 s (CPU), under the 240 s limit.

## In flight / next steps

1. Final gate on the 72 fresh files: `v2base_held.json` (today's app, PR #485 code) and `v2new_held.json` (wt-integ)
   were running at handoff. If missing, rerun: `bash run_v2.sh held v2base <main worktree>` and
   `bash run_v2.sh held v2new wt-integ` (both in `issue449/`). Report as measured, never tune on these 72. Gate per
   design: useful starts ≥ Plex, story files ≤ Plex, sections found ≥ Plex, no file worse than v2base.
2. Write the results (both truth sets, timing) into `design.md` "## Results".
3. Owner decision likely needed: "sections found ≥ Plex" may be unreachable without copying Plex's story sections
   (Plex marks every text stretch). Present numbers, recommend.
4. Architecture Review on wt-integ diff vs PR #485 (worker concurrency, publish-first, node protocol unchanged = 1).
5. Full suite (verifier, 8 workers), push `stevezau/credits-sections-pr2`, open PR 2 against dev (stacked on #485).
6. After merges: deploy :dev to sflix + storage node, live audit, #449 reply (owner OKs wording first).

Scripts: `run_phase2.sh <half> <tag> <code dir>` (truth v1), `run_v2.sh` (truth v2), `one_reader.py` (one file, debug
logs, no cache), `timing.py`. Frames for a file: `python -m tools.markers_eval sections-detail <sample.tsv> <n> <from>
<to> <out dir>`.
