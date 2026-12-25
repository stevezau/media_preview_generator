# Integration test stack

Brings up Emby, Jellyfin and Plex against a shared synthetic media library, so the app can be tested against real
servers. It uses its own host ports (Emby 8096, Jellyfin 8097, Plex 32401) and config volumes, and media generated
locally, so it never touches a server you already run.

## TL;DR — the four scripts

```
./tests/integration/up.sh                # bring stack up (idempotent)
./tests/integration/record-cassettes.sh  # re-record VCR cassettes
./tests/integration/down.sh              # stop, KEEP volumes
./tests/integration/wipe.sh              # stop, WIPE volumes (full reset)
```

`up.sh` is safe to re-run any time. It generates media if missing,
brings up containers, waits for health, and captures credentials into
`servers.env`.

## First-time setup

1. Bring the stack up:

   ```bash
   ./tests/integration/up.sh
   ```

   This runs `generate_test_media.sh`, brings up the containers,
   waits for health, then runs `setup_servers.py` to capture
   credentials and create the Movies libraries. Output: `tests/integration/servers.env`.

   Plex stays unclaimed and the tests reach it through `plex-proxy` (port 32402), which is enough for every test
   here. For Plex Pass features, start it once with `PLEX_CLAIM=claim-XXXXXXXX` (a 4-minute token from
   <https://plex.tv/claim>); the claim persists in the `plex_config` volume.

2. The stack is now ready for cassette recording or live integration tests.

## Subsequent runs

```bash
./tests/integration/up.sh
```

The persisted volumes keep Plex's library, Emby's auto-seeded admin and Jellyfin's injected API key across restarts.

## Recording cassettes

```bash
./tests/integration/record-cassettes.sh           # only missing
./tests/integration/record-cassettes.sh --clean   # drop + re-record what this script records
```

Reads `servers.env`, exports the env vars the cassette tests expect, and runs `pytest --record-mode=once` against the
three `test_servers_*_vcr` modules. The other cassettes are recorded on servers of your own (see
`tests/cassettes/README.md`); `--clean` leaves them alone. Cassettes are scrubbed at record time (see
`tests/helpers/vcr_scrub.py`) and land under `tests/cassettes/`.

The script ends by checking that no credential or server address reached a cassette. To run that check on its own:

```bash
pytest -m tooling --no-cov tests/test_cassettes_are_clean.py
```

Then commit the cassettes alongside the test changes that needed them.

## Running the integration suite

```bash
pytest -m integration -n 0 --no-cov tests/integration/
```

The integration tests are excluded from the default `pytest` run
(which covers the fast unit suite) — they only fire when the marker is
selected. A test whose server isn't set up is skipped; set `REQUIRE_LIVE_SERVERS=1` to fail it instead. Run them
serially (`-n 0`): many tests publish for the same films on the same servers.

The server images are pinned to exact versions in `docker-compose.test.yml`. Nothing proposes updates for them, so
raise a version there by hand.

## Tear-down

```bash
./tests/integration/down.sh   # stops containers, KEEPS volumes (next ./up.sh is fast)
./tests/integration/wipe.sh   # stops containers AND wipes volumes
```

Use `wipe.sh` only when you want a clean slate (testing the bootstrap
flow itself, or recovering from a corrupt volume). Otherwise prefer
`down.sh` — the captured tokens persist so iteration is fast.
