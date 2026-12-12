# File-start idents: a stretch at 0 s must be 20 s long

Start here after a context reset. Evidence (local only, holds library paths): the `split-openings` folder of the
markers eval cache, `FINDINGS.md` "Round 2".

## The problem

Season audio took a studio or network ident for the intro when it opens every episode of a season. On the labelled sets
12 answers started in the file's first 2 s and were shorter than 20 s, and 11 were one of these:

- Toei Animation's logo;
- FX's rating card and logo;
- the Star Trek logo;
- BBC Earth;
- A&E's content warnings;
- a FOX promo bumper;
- the rating cards of streaming releases.

Frames of six of them were checked by eye. In most of these episodes the ident is the only stretch the whole season
shares, so the rule that lets a file-start pick give way to a later title sequence has nothing to give way to.

## The rule

A stretch starting in the first 2 s must be at least 20 s long (was 10 s). The online-logo rule in `decide.py` uses the
same limits (a test keeps them equal), so an IntroDB or TheIntroDB intro starting in the first 2 s and shorter than
20 s is dropped as a logo too. On the labelled sets the 3 such online intros between 10 and 20 s were all wrong.

What counts as the intro: [split-openings.md](split-openings.md), "What counts as the intro".

## Measured

Labels v3: the v2 labels with 67 wrong answers and 10 right ones rechecked frame by frame by five labelling agents.
The agents were shown the two stretches without being told which came from this app. 14 of the 67 turned out right.
1 of the 10 controls flipped (Utopia S01E06: writer credits on black after the logo), so the recheck is not free of
bias toward this app. The 337 episodes that still exist on disk, both sets, a season on every disk:

| | right | wrong | missed |
|---|---|---|---|
| 10 s | 163 | 65 | 105 |
| 20 s | 161 | 54 | 118 |
| 22 s | 160 | 52 | 121 |

No answer moved somewhere else: 11 wrong and 2 right answers became no answer.

## What it breaks

- A Real Bugs Life S02E01: 0-13 s, label 6-13 s (the title card after a short logo).
- The Movies S01E05: its opening (12.5-96.7 s) fails the end-picture check. The block was taken only because a 0-11.4 s
  ident before it passed every guard alone, the anchor rule.

22 s would also lose Over the Garden Wall S01E02, whose theme opens the file and runs 21.4 s, for 2 more wrong answers
(One Piece S11E52's Toei logo, 21.1 s, and Atlantic Crossing S01E08's PBS and Masterpiece idents, 21.5 s).

## Tried and not taken

- A continuation piece joining with half the anchor's support instead of the season's quorum: +1 right
  (Hell's Kitchen S14E12), -1 right (Hoarders S08E15 joins the definition cards that follow every title), +1 wrong.
  A tail some episodes share is often not intro by the rule.

## Next: idents found in other shows

An ident also opens episodes of other shows. Matching the first minute of an episode against the first minute of
episodes of other shows finds it. The match must be at least 3 s long, cover at most 15 s, agree on at least 70 % of
its points, be at most 30 % silence, and form a chain from the file's start. Measured agreement: 0.78-0.95 for real
idents (FX across three shows, HBO, Netflix). False matches (quiet noise, a fade to silence) agree on 0.46 or less, or
are mostly silence.

With only the labelled files to compare against, it removed 3 more wrong answers and moved the start of 10 right
answers past the ident. A library has many more shows per network to compare against. This needs a library-wide
lookup of file starts.

## Live, after the split-openings Redo

On the 337 episodes, season audio ran on 222 and matched this harness on 220. The other 115 were decided by chapters,
Plex's own marker or agreeing online sources. Published answers: 147 right, 51 wrong, 134 missed. Season audio decided
alone on 80 of them: 44 right, 36 wrong.

The online answers this app holds back are mostly wrong against the labels: IntroDB is right on 9 of 24, TheIntroDB on
7 of 16, SkipDB on 2 of 9.

## Versions

Season audio goes from 11 to 12 and the decision rules from 6 to 7. The bell card says "finds the whole intro when
part of it differs between episodes, and ignores the logos and rating cards that open an episode" (v11 is not released
yet, so the card names both). The pair runs (9) and the end-picture check (4) are unchanged.
