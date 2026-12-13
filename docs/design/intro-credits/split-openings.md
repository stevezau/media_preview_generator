# Split openings: pieces judged as one block

Approved by the owner on 2026-12-12. Season audio version 11.

## The problem

Some openings are split by a stretch that differs between episodes: a couch gag, or an edit that runs longer or shorter.
The matcher's gap bridge is 3.5 s, so it finds the pieces as separate clusters. Season audio then picked one piece, or
passed the opening over when the piece it ranked first failed a guard. Blade Runner 2099 S01E02 and The Simpsons are the
motivating shapes: a first piece, a short varying middle, a second piece.

## The rules

Rule A, the block. Before the guards judge a cluster, season audio joins it with the clusters that follow it in this
episode and in its partners. Another cluster joins when all of these hold:

- It is at least 8 s long and has the quorum.
- It lies within 8 s of the block, or overlaps it by at most 1 s.
- At least half of its own partners also match the block's neighbouring piece, with their alignment moved by at most
  8 s from one piece to the next (the varying middle runs longer or shorter there).
- The block stays within 120 s.

The block runs from the first piece's start to the last piece's end, with the weakest piece's support. The guards judge
it as one stretch: the dense core over every piece's partners, and the end picture at the block's end, so a first piece
that ends on the varying middle is kept inside a block that ends on the title card.

Rule B, the end-picture check uses the median of three partners instead of two. One partner from another release no
longer decides the check alone.

The anchor rule. A block that passes every guard but the end picture is still taken whole when the cluster it was
built from passes all of its guards alone. Star Trek: TNG S01E01's block starts at 0.7 s, so its end picture is
checked, and that check fails; its second piece starts after 30 s and passes alone: the opening is the block. A block
that fails another guard (cut by the fingerprint window, no dense core) is not rescued.

A pick starting in the first 2 s still gives way to a later title sequence. The later block is assembled only from
clusters that start after the pick, so it can't join back into the bumper, and it must pass every guard with no anchor
rule.

## What counts as the intro

The intro is the opening a viewer means to skip: the show's title sequence, with the theme montage before its card
when the montage's shots are the same in every episode. A teaser of this episode ("coming up", "this time on"), a
recap, a cold open, a network ident and an episode title card after the show's card are not part of it, even with the
theme playing under them. The labels below follow this rule (owner, 2026-12-12).

## Measured

Measured with `tools/markers_eval season-truth --library-folder ...` (real end-picture decodes), so each season is
matched across every disk of the library as the app matches it, against openings labelled from each episode's frames.
An answer is useful when its end is within 5 s of the label and its start within 15 s.

| Set | Before (useful / wrong / missed) | After | Fixed | Broken |
| --- | --- | --- | --- | --- |
| Labelled sample, 232 episodes | 79 / 67 / 83 | 99 / 51 / 79 | 26 | 7 |
| Held-out sample, 107 episodes from 106 other shows | 48 / 32 / 26 | 53 / 27 / 26 | 8 | 4 |

Fixed: became useful. Broken: was useful and no longer is, or had no answer and now has a wrong one.

The first measurement matched each season within its own folder only, so a season spread over several disks was
matched as a part-season and the counts didn't match the app's answers; the harness now takes the library's folders,
and with them its answers match the app's on a live job. 23 reality-show labels were checked against the rule above;
19 now include the montage.

The held-out sample was drawn and labelled after the rule was chosen and never used to tune it. The anchor rule rescues
only the end picture: a block that fails another guard because of a joined piece is not taken (one labelled episode,
Abandoned Engineering S09E12, is missed for it where the prototype found it). Tried on whole seasons and left out:

- two end-picture partners instead of three: the same useful count over both samples;
- dropping the pieces after the anchor when the block fails its end picture: two fixed, two broken;
- requiring a piece joined before the anchor to start on the same picture as in its partners: three fixed, two broken,
  one of them Monarch: Legacy of Monsters S01E05, a real split opening;
- silence where two pieces meet: chromaprint shows none there, even where the label notes a silent gap.

Fixed, among others: The Simpsons (couch gag), Star Trek: TNG, Game of Thrones, Babylon 5, Ballers, Monk, Monarca,
The Durrells, Muster Dogs, X-Men '97, The Flight Attendant, Why Women Kill and Planet Earth III (rule B). Blade Runner
2099 S01E02 now starts at its title sequence (74 s, was 108 s) but ends at the writer credit, 6 s before the label,
where TheIntroDB ends it too.

## What it breaks

Shared audio right next to the opening that is not the opening is joined into the block, and audio alone can't tell
it apart (the gap, the support and the alignment change don't separate these from the fixes):

- an episode's own lead-in before the title animation (RuPaul's Drag Race), the tail of a cold open's music (Hidden
  Assets) and a teaser two episodes share (Life at the Waterhole);
- NOVA's funding credits after the opening;
- The Golden Girls' producer credits over the exterior shot after the title card;
- network idents before the opening (The Uncanny Counter).

Rule B drops an opening that fades into the episode, so that its last second differs between episodes (DC Super Hero
Girls S01E01, Parenthood S01E02): the median of three partners is below the share the mean of two passed.

## Compared with Plex

Plex's own detection ran on a throwaway Plex server over the 65 seasons where pieces are joined (91 labelled
episodes). Useful / wrong / missed: Plex 34 / 26 / 31; this app before the change 21 / 56 / 14, after 47 / 35 / 9. This
app is useful where Plex isn't on 24 of them, Plex where this app isn't on 11: the joins above (Hidden Assets, The
Golden Girls, The Uncanny Counter) and single cases (Flight of the Conchords, Ten Year Old Tom S02E13, X-Men '97
S02E05, Dimension 20 S15E08, Hoarders S08E01, The Fresh Prince of Bel-Air S05, Planet Earth III S01E04).

Plex fingerprints the first half of each episode (this app 35 %, at most 900 s; one labelled opening runs past that, American Horror Story S13E09's
at 654-716 s),
and clears a season's intros when fewer than half its episodes have one (every wrong answer here is already found by at
least half of its season, so the rule would remove only useful ones). Plex cuts several split openings short or misses
them (Blade Runner 2099 S01E02: its first piece only; Ballers S04E01: none).

Existing tests changed: a logo and a music bed now chain into a 0-30 s block (the fake end-picture check is told
where the block ends), the end-picture partner count, and the season audio version in the answer-version and card
tests.

## Out of scope

The matcher and the decision step, the pair runs, the end-picture check's own version, file-start idents ([file-start-idents.md](file-start-idents.md)), reality-show
openings and the dense core length.

## Versions

Season audio goes from 10 to 11, so stored answers are held until the user picks Redo or Keep on the bell card. The
card says "finds the whole intro when part of it differs between episodes".

The end-picture check's version stays 4. A cached share is keyed per file, partner and stretch, and how a share is
measured did not change. The partner count and the block only change which shares are asked for and how they combine,
and that lives in season audio's verdict. A block's new stretch is a new key, so it is measured fresh. Bumping the
check's version would throw away valid shares and force decodes again. The pair runs' version stays 9, because the runs
are unchanged.
