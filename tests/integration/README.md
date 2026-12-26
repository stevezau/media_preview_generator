# Integration test stack

Brings up Emby, Jellyfin and Plex against a shared synthetic media library, so the app can be tested against real
servers. It uses its own host ports (Emby 8096, Jellyfin 8097, Plex 32401) and config volumes, and media generated
locally, so it never touches a server you already run.

## Scripts

<a id="tldr--the-four-scripts"></a><a id="first-time-setup"></a><a id="subsequent-runs"></a><a id="tear-down"></a>

```bash
./tests/integration/up.sh                # bring the stack up (safe to re-run)
./tests/integration/record-cassettes.sh  # record missing VCR cassettes
./tests/integration/down.sh              # stop, keep volumes
./tests/integration/wipe.sh              # stop and erase volumes (full reset)
```

`up.sh` generates the test media if missing, starts the containers, waits for health, creates the Movies libraries and
writes credentials to `tests/integration/servers.env`. The volumes keep them for later runs.

Plex stays unclaimed and the tests reach it through `plex-proxy` (port 32402), which is enough for every test here. For
Plex Pass features, start it once with `PLEX_CLAIM=claim-XXXXXXXX` (a 4-minute token from <https://plex.tv/claim>). The
claim stays in the `plex_config` volume.

## Running the integration suite

```bash
pytest -m integration -n 0 --no-cov tests/integration/
```

The default `pytest` run leaves these out. A test whose server isn't set up is skipped; `REQUIRE_LIVE_SERVERS=1` makes
it fail instead. Run them with `-n 0`: many tests publish for the same films on the same servers.

The server images are pinned in `docker-compose.test.yml`.

## Recording cassettes

```bash
./tests/integration/record-cassettes.sh           # only missing
./tests/integration/record-cassettes.sh --clean   # delete and re-record what this script records
```

It records `tests/servers/test_{plex,emby,jellyfin}_vcr.py`, except the classes that need
[servers of your own](../servers/cassettes/README.md#recording-against-servers-of-your-own), and ends by checking that
no credential or server address reached a cassette. Commit the cassettes with the test changes that needed them.
