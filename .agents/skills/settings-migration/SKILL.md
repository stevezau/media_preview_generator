---
name: settings-migration
description: Use when a change needs a settings.json schema step (renaming, moving or removing a stored setting, or reshaping stored data), or when you are about to edit media_preview_generator/upgrade.py.
---

# Add a settings schema migration

`settings.json` is the only source of truth for configuration. A schema step in `media_preview_generator/upgrade.py`
runs once per install, when `_schema_version` is below the step's number. Users on `:dev` get it on their next
start, so a wrong step ships to real settings files. Touching `upgrade.py` is an Opus trigger for `safety-review`.

## Steps

1. Take the next number from the real head: `git fetch origin`, then
   `git show origin/dev:media_preview_generator/upgrade.py | grep -n "CURRENT_SCHEMA_VERSION = "`. Two branches that
   both claim the same number collide at merge.
2. Write `_migrate_to_v<N>(sm) -> list[str]` next to the others. It returns notes (one short string per change,
   starting `v<N>:`), or `[]` when there was nothing to do. Copy the shape of the newest one.
3. Make it idempotent: calling it twice changes nothing, and it copes with a value that is already migrated, missing
   or the wrong type (hand-edited files exist).
4. Wire it in `_migrate_schema`: add `if current < <N>: _run(<N>, _migrate_to_v<N>)` after the last step, add a line
   to the docstring's migration list, and raise `CURRENT_SCHEMA_VERSION` to `<N>`.
5. If the user should hear about it, add `_USER_FACING_NOTES[<N>]` in plain words (`.claude/rules/writing.md`: no
   setting keys, no internals). A step that returns no notes adds no line to the notice.
6. Update the code that reads the setting in the same change, and the defaults in `settings_manager.py` if the key
   is new or gone.
7. Tests in the newest `tests/test_upgrade_schema_v*.py`, in a `TestMigrateToV<N>` class (copy `TestMigrateToV23` in
   `test_upgrade_schema_v15_to_v24.py`): the step on a file
   in the old shape, the step on one already migrated (returns `[]`, changes nothing), and `_migrate_schema` from
   `_schema_version` `<N>-1` ending at `CURRENT_SCHEMA_VERSION` with the notice. Seed settings in the shape
   the app really writes.
8. Run `pytest --no-cov tests/test_upgrade*.py tests/test_worker_group_migration.py -q`.

## Rules

- Never edit a released step to change what it does: a step that has run is not replayed. Repair forward with a new
  step. Comments and docstrings are fine to fix.
- A file with a `_schema_version` above `CURRENT_SCHEMA_VERSION` is refused (`SchemaDowngradeError`). That is the
  rollback guard: don't weaken it. The app copies `settings.json` to `settings.json.pre-v<N>.bak` before migrating.
- Never delete a user's data without a note and a copy: say what moved or went in the notes.
- `markers.db` has its own version steps (`MIGRATIONS` in `media_preview_generator/markers/store_schema.py`): always
  copy the file before a bump, and fold away nothing a `:dev` user needs. The comment there is the policy.
