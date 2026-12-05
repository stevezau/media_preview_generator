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

## In flight / next steps (2026-12-04)

CJK credits reader added (design.md "Chinese, Japanese and Korean credits"): app ahead of Plex on all three sets, no
file worse. Runners with the script models: `s_run_v3.sh` / `s_run_f3.sh` (models in `issue449/cjk/`); `rescore.py IN
OUT` re-judges a run after a truth fix. Title-card commit b9f8379b still needs the owner's OK (the owner said "leave title
cards" before the "better than Plex" goal).


Final proof done (design.md "Cast lists and title cards; fresh3 proof"): app ahead of Plex on every measure, films and
episodes, on the tuning files, fresh2 and fresh3. Fresh3 is now spent: build a new sample (seed 4494, exclude all four
sample TSVs) before any further tuning claim. Runner for a single truth file: `run_f3.sh held <tag> <code dir>`.

1. Full suite (verifier, 8 workers), Architecture Review on the PR 2 diff (node op gained `server_sections_s`; old
   nodes ignore it).
2. Push `stevezau/credits-sections-pr2`, open PR 2 against dev (stacked on #485).
3. After merges: deploy :dev to sflix + storage node, live audit, #449 reply (owner OKs wording first).

Scripts: `run_v2.sh` / `run_v3.sh <half> <tag> <code dir>`, `sum.py NEW BASE` (totals + per-file changes), `cmp.py`.
Harness cache entries written by the lab container are root-owned: fix them from a container, not the host.
