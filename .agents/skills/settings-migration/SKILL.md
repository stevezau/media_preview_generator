---
name: settings-migration
description: Use when a change needs a settings.json schema step (renaming, moving or removing a stored setting, or reshaping stored data), or when you are about to edit media_preview_generator/upgrade.py.
---

# Add a settings schema step

A step in `media_preview_generator/upgrade.py` runs once per install, when `_schema_version` is below its number. Users on
`:dev` get it at their next start, so a wrong step damages real settings files.

1. Take the next number from the real head, or two branches collide at the merge: `git fetch origin`, then
   `git show origin/dev:media_preview_generator/upgrade.py | grep -n "CURRENT_SCHEMA_VERSION = "`.
2. Write `_migrate_to_v<N>(sm) -> list[str]` after the newest one and in its shape. It returns one note per change, starting
   `v<N>:`, or `[]` when there was nothing to do. Running it twice changes nothing, and it copes with a value that is already
   migrated, missing or the wrong type: people edit this file by hand.
3. In `_migrate_schema`, add `if current < <N>: _run(<N>, _migrate_to_v<N>)` and a line in the docstring's list, and raise
   `CURRENT_SCHEMA_VERSION`.
4. If the user should hear about it, add `_USER_FACING_NOTES[<N>]` in plain words, without setting keys.
5. Change the code that reads the setting, and its default in `settings_manager.py`, in the same commit.
6. Test it in the newest `tests/test_upgrade_schema_v*.py`, in a `TestMigrateToV<N>` class: a file in the old shape, one
   already migrated (`[]`, nothing changes), and `_migrate_schema` from `<N>-1` to `CURRENT_SCHEMA_VERSION` with its notice.
   Seed settings in the shape the app really writes.
7. Run `pytest --no-cov tests/test_upgrade*.py tests/test_worker_group_migration.py -q`.

## Never

- Never change what a released step does. It has already run and won't run again: repair with a new step.
- Never weaken the rollback guard: a file with a newer `_schema_version` is refused (`SchemaDowngradeError`).
- Never delete a user's data without a note that says what moved or went. The app copies the file to
  `settings.json.pre-v<N>.bak` before migrating.

`markers.db` has its own steps (`MIGRATIONS` in `markers/store_schema.py`); the comment there is the policy.
