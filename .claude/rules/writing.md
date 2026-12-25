---
paths:
  - "README.md"
  - "CONTRIBUTING.md"
  - "DOCKERHUB_README.md"
  - "SECURITY.md"
  - "AI_POLICY.md"
  - "ca_profile.xml"
  - "docker-compose.example.yml"
  - "nodes/*/docker-compose.yml"
  - "docs/**"
  - "unraid-templates/**"
  - "nodes/**/README*.md"
  - "emby-plugin/**/README.md"
  - "jellyfin-plugin/**/README.md"
  - "media_preview_generator/**"
---

# Writing for users

Applies to every word a user reads: README, CONTRIBUTING, `DOCKERHUB_README.md`, SECURITY.md, AI_POLICY.md, the
compose files, the Unraid templates and `ca_profile.xml`, plugin and node READMEs, `docs/`, the app's templates and JS strings, and Python strings that reach a
user (API errors, job logs, notifications, readiness cards, Library Health reasons, the container log). Release
notes too. Code comments, docstrings, `.claude/` and commit messages are not covered.

The test for every sentence: does the reader need it to decide or do something? If not, cut it.

## Rules

- **Task first.** Say what to do or what happens. How it works comes after, under its own heading, or not at all.
- **One home per fact.** Explain a thing once, on the page or screen that owns it. Everywhere else links there. In
  the app a control gets a label and at most one of: hint, tooltip, info panel. Never the same sentence in two.
- **No history or internals.** No "used to", "no longer", "was removed", "older versions", issue or PR numbers,
  function, class, table or column names, setting keys in prose (keys belong in reference tables and config
  examples), "strategy 2c", or measurements from our own hardware. Those go in commit messages.
  A version number belongs only where the reader must check theirs.
- **Plain statements.** Say what a thing is. No "not X, it's Y", "X rather than Y", "this is deliberate", "this is
  normal", "isn't a bug". Say Y.
- **No em or en dashes** as punctuation. Use a period, comma, colon or parentheses. A lone `—` as an empty-value
  placeholder is fine. (CI checks this.)
- **No padding words**: genuinely, deliberately, simply, quietly, seamless, robust, effortless, powerful,
  worth noting, it's important to note, under the hood, out of the box, the best part.
- **No rule of three** for rhythm, no tagline sentences, no closing summaries.
- **Formatting.** Bold only for a UI name the reader has to find. No `**Label:**` lead-in on every bullet. No emoji
  as decoration. Sentence case for headings, buttons, toasts and badges. Bullets only for parallel items.
- **Point at real places.** Name a page, tab or button exactly as it appears on screen. Check it exists.
- **Reassure once.** "Nothing is deleted" belongs on the one control where someone would worry. "You can change
  this later" appears at most once per flow.
- **Errors** say what failed, why, and what to do: `Couldn't <verb> <thing>: <reason>`. In JS use
  `showFailure(action, err)` (`app.js`); its title is the action, never a bare "Error". No "Unknown error" or
  "Something went wrong" alone; say what is known.
- **Warnings that protect someone's library or data stay.** Cut their padding, never their facts.
- **Be specific.** A number, a name, an example.

## Strings code depends on

- Before changing a string that looks parsed, grep `media_preview_generator/` and `tests/` for it. Reasons stored
  in SQLite or `settings.json` and matched later (`startswith`, `==`, `LIKE`) keep accepting the old wording.
- Never change text this app writes into Plex, Emby or Jellyfin (marker tags, chapter names, segment types, plugin
  names, file and folder names) without asking the owner.
- Job log lines keep their `LEVEL - ` prefix; `job_modal.js` colours lines by it.

## Glossary (one name per concept)

- **preview**: the scrubbing images this app makes. One image in it is a **thumbnail**. **BIF** only when naming
  the Plex/Emby file; **trickplay** only when naming Jellyfin's feature. Not scrubber images, preview frames, tiles.
- **chapter thumbnails**: the Plex chapter images feature.
- **Intro & Credits**: the feature. **markers**: what it writes. Not skip markers.
- **loudness analysis**: the feature.
- **analyse**, **analysed**, **analysing**: British spelling. Keep Plex's own names as Plex writes them (its
  **Analyze** button, **Analyze audio tracks for loudness**).
- **voice activity**: Plex's map of where people speak, which subtitle auto-sync uses. The feature and the job type.
- **server**: a Plex, Emby or Jellyfin server; the page is **Servers**. Not vendor, sibling server, destination.
- **this app**: the app talking about itself. Not we, our, ours. **Media Preview Generator** in titles.
- **job**: one unit of work on the Dashboard. Not run, sweep, pass, batch, chain. **Scan** means only Plex's own
  library scan and the **Recently added scan**.
- **worker**: one slot that processes one file at a time. **worker group**: a set of workers and their settings.
- **node**: another machine running part of the work: a **worker node** or a **Plex database node**. Not remote
  node, marker agent, helper.
- **Pause schedule** and **Pause all**. Not quiet hours, global pause.
- **access token**: what signs in to this app. Not API token, authentication token. **webhook secret** is separate.
- **Sign in**, **Sign out**. Not Login, Logout.
- **Plex config folder**. Not Plex data folder.
- **frame cache**: reusing extracted frames across servers.
- **Pending**: a job waiting to start. Not queued, waiting.
- **Check again**: every re-check button. **Check now** is used before anything has been checked.
- **Re-detect**: read a file's markers again.
- **Retry**: run a failed job again.
- Docs links in the app point to mediapreviewgenerator.dev.

## Release notes

Title: the headline change in plain words. Body: **New** and **Fixes**, one line per change, written for the
person upgrading: what they will notice. Issue link at the end of the line. Keep a **Before you upgrade** section
when they must do something. No migration numbers, internal names, `@` mentions or own-server measurements.

## Checking

`python scripts/check_prose.py` flags dashes, padding words, American spellings of "analysed" and doubled words; CI
runs it. It finds the mechanical tells only.
Reread what you wrote as someone who has never seen this app.
