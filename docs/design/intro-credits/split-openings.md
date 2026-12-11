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

## Measured

Measured with the season-truth harness of `tools/markers_eval` (real end-picture decodes) against openings labelled
from each episode's frames. An answer is useful when its end is within 5 s of the label and its start within 15 s.

| Set | Before (useful / wrong / missed) | After | Fixed | Broken |
| --- | --- | --- | --- | --- |
| Labelled sample, 230 episodes | 65 / 86 / 79 | 87 / 70 / 73 | 30 | 9 |
| Held-out sample, 107 episodes from 106 other shows | 42 / 39 / 26 | 48 / 34 / 25 | 11 | 7 |

Fixed: became useful. Broken: was useful and no longer is, or had no answer and now has a wrong one.

The held-out sample was drawn and labelled after the rule was chosen and never used to tune it. The anchor rule rescues
only the end picture: a block that fails another guard because of a joined piece is not taken (one labelled episode,
Abandoned Engineering S09E12, is missed for it where the prototype found it). Rule B alone moves the labelled sample to
67 / 86 / 77. A gap of 12 s gives the same counts as 8 s. Dropping the pieces after the anchor when the block fails its
end picture was +1 over both samples and was left out.

Fixed, among others: Blade Runner 2099, The Simpsons (couch gag), Star Trek: TNG, Game of Thrones, Babylon 5, Monarca,
The Durrells, Muster Dogs, X-Men '97, The Flight Attendant, Why Women Kill and Planet Earth III (rule B).

## What it breaks

Shared audio right next to the opening that is not the opening is joined into the block, and audio alone can't tell
it apart (the gap, the support and the alignment change don't separate these from the fixes):

- reality and documentary shows whose theme montage runs into the logo card, where the label marks only the card:
  Hoarders, RuPaul's Drag Race, Astronauts: Do You Have What It Takes?, Life at the Waterhole;
- NOVA's funding credits after the opening;
- The Golden Girls' producer credits over the exterior shot after the title card;
- network idents and a chapter card before or after the opening (The Uncanny Counter, Black Summer);
- the tail of a cold open's music (Hidden Assets).

Existing tests changed: a logo and a music bed now chain into a 0-30 s block (the fake end-picture check is told
where the block ends), the end-picture partner count, and the season audio version in the answer-version and card
tests.

## Out of scope

The matcher and the decision step, the pair runs, the end-picture check's own version, file-start idents, reality-show
openings and the dense core length.

## Versions

Season audio goes from 10 to 11, so stored answers are held until the user picks Redo or Keep on the bell card. The
card says "finds the whole intro when part of it differs between episodes".

The end-picture check's version stays 4. A cached share is keyed per file, partner and stretch, and how a share is
measured did not change. The partner count and the block only change which shares are asked for and how they combine,
and that lives in season audio's verdict. A block's new stretch is a new key, so it is measured fresh. Bumping the
check's version would throw away valid shares and force decodes again. The pair runs' version stays 9, because the runs
are unchanged.
