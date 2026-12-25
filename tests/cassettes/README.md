# Vendor-API Contract Cassettes

Recorded HTTP request/response pairs for Plex, Emby, and Jellyfin API
boundary functions. Captured once with [pytest-recording] / [vcrpy]
against a live server, replayed forever in CI.

## Why these exist

The production "Plex 500s when `type=` is omitted" bug shipped because the
unit test mocked `plex.fetchItems` and asserted on a substring of the URL.
It didn't catch the missing required parameter because the mock
returned items regardless. Cassettes capture the exact API contract
(URL shape, request body, headers, status codes, response shape) so any
future change that strays from the recorded shape fails fast.

## Layout

One directory per test module, one file per test, named `Class.test_name.yaml`
(parametrized tests add `[param]`):

```
tests/cassettes/
├── test_servers_plex_vcr/
├── test_servers_emby_vcr/
├── test_servers_jellyfin_vcr/
├── test_servers_markers_vcr/          # Plex marker read, Jellyfin bridge markers
└── test_servers_emby_markers_vcr/     # Emby bridge markers, versions, Premiere
```

## Replaying

No server needed:

```bash
pytest --no-cov -n 0 tests/test_servers_plex_vcr.py
```

## Recording against the test stack

`test_servers_plex_vcr`, `test_servers_emby_vcr` and most of `test_servers_jellyfin_vcr` are recorded against the
Docker test stack. Delete the cassettes to record again, then:

```bash
./tests/integration/up.sh
./tests/integration/record-cassettes.sh
```

The script records only the cassettes that are missing. The other classes need [servers of your
own](#recording-against-servers-of-your-own).

`--record-mode=once` is what records. While it is given, the `vcr` tests can reach any host, with Plex read from
`VCR_PLEX_URL` and `VCR_PLEX_TOKEN`; every other test, and every run without it, still can't.

Afterwards:

1. Compare the new cassette with the old one. Its structure should look alike. New headers or a changed response shape
   are the API drift the cassette is there to catch.
2. Run the check that no credential or server address got into a cassette. The repository is public, so a token in a
   committed cassette is a leaked token:

   ```bash
   pytest --no-cov -n 0 -m tooling tests/test_cassettes_are_clean.py
   ```

3. Commit the new cassette and the test changes together.

## Scrubbing

The `vcr_config` fixture in `tests/conftest.py` and `tests/helpers/vcr_scrub.py` replace sensitive data with `FAKE_*`
values while recording:

- the headers `X-Plex-Token`, `X-Emby-Token`, `Authorization`, `Cookie`, `Set-Cookie`, `Private-Network-Access-Id` and
  `Private-Network-Access-Name` (Emby sends its server id and host name in those two);
- the query parameters `X-Plex-Token` and `api_key`;
- the host and port of every request;
- the user id: the value of every environment variable whose name ends in `_USER_ID`, recorded as `FAKE_USER_ID`;
- server ids, names and addresses, the Plex account's email, country and library UUIDs in the answers, and every item
  that isn't one of the synthetic files;
- the name or title of an answer that has no path to judge it by, such as an error.

If you add a new vendor or auth mechanism, extend the `filter_headers` and `filter_query_parameters` lists in
`tests/conftest.py` before you record.

**If a cassette is recorded with an empty or placeholder body**, the scrubber didn't take the item for one of the
synthetic files. It keeps a listed item only when every path in it is one of the library folders in `_STACK_FOLDERS`
(`tests/helpers/vcr_scrub.py`) or a `Test ...` or `Synth ...` file inside one. An item with no path at all is dropped
from a listing too. Add a new folder to `_STACK_FOLDERS`. The recording run still passes, because it sees the real
answer; only the replay fails.

The scrubber also runs when a cassette is loaded, so after changing it, run all the `test_servers_*_vcr.py` modules.

## Recording against servers of your own

`test_servers_markers_vcr`, `test_servers_emby_markers_vcr` and two `test_servers_jellyfin_vcr` classes
(`TestJellyfinItemMissingContract`, `TestJellyfinTrickplayRegistrationContract`) are recorded against throwaway
servers you set up yourself.

Make the media with `tests/cassettes/generate_synth_media.sh <output folder>`, and mount it read-only in every server:
`synth-chapters` at `/media/synth-chapters` and `synth-movies` at `/media/synth-movies`. Another FFmpeg writes files of
another size, so set `SYNTH_E02_SIZE` in `tests/test_servers_emby_markers_vcr.py` to the size of your S01E02.

What each class needs on top of that:

| Tests | Variables | Server |
| --- | --- | --- |
| `TestPlexMarkerReadContract` | `VCR_PLEX_URL`, `VCR_PLEX_TOKEN` | Plex, with S01E01's intro (0:10 to 0:40) and credits (1:40 to 2:00) already written by this app |
| `TestJellyfinBridgeMarkersContract`, `TestJellyfinTrickplayRegistrationContract` | `JELLYFIN_URL`, `JELLYFIN_TOKEN` | Jellyfin with the Media Preview Bridge plugin |
| `TestJellyfinItemMissingContract` | `JELLYFIN_URL`, `JELLYFIN_TOKEN` | the same; Jellyfin 12.0 for `test_an_alternate_version_is_not_missing` |
| `TestEmbyBridgeMarkersContract`, `TestEmbyItemMissingContract`, `TestEmbyVersionsContract`, `TestEmbyPremiereRegistrationContract` | `EMBY_URL`, `EMBY_TOKEN`, `EMBY_USER_ID` | Emby 4.10 with the Media Preview Bridge plugin, no Emby Premiere key, and nothing stored on the episodes |
| `TestEmbyWithoutTheBridgeContract` | `EMBY49_URL`, `EMBY49_TOKEN`, `EMBY49_USER_ID` | Emby 4.9 whose plugin wrote S01E02's intro (0:17 to 0:47) and credits (from 1:40), then had its DLL moved away |

Jellyfin 12.0 leaves owned alternate versions out of an API-key `/Items?Ids=` answer while `/MediaSegments/<id>` still
answers for them, which is what `test_an_alternate_version_is_not_missing` pins.

The tests remove the markers they post. Export the variables and record, for example:

```bash
JELLYFIN_URL=http://<your-jellyfin>:8096 JELLYFIN_TOKEN=<token> \
  pytest --no-cov -n 0 tests/test_servers_jellyfin_vcr.py -k 'ItemMissing' --record-mode=once
```

Then follow the three steps [above](#recording-against-the-test-stack), and also search the cassettes for each token
and user id you used, in case a server answered with one:

```bash
grep -rlF -e "<token>" tests/cassettes/ && echo "LEAK" || echo "clean"
```

## Contracts worth knowing

- `TestEmbyItemMissingContract` pins how Emby answers an item id it doesn't have (per user: 404; API key: an empty
  `Items` list), which Check servers uses to tell a deleted item from a failed read.
- An empty `/Items?Ids=<id>` answer is asked again by id (`/MediaSegments/<id>`), so
  `TestJellyfinItemMissingContract.test_an_id_jellyfin_doesnt_have_is_missing.yaml` holds that 404 twice. Its third
  entry is a hand copy of the first; a re-record replaces it with a real answer.
- Jellyfin answers `/Items?Ids=<id>` without `Path` or `MediaSources`, so for exactly that request the scrubber keeps
  each item's `Id` and `Type` only instead of emptying the list.

[pytest-recording]: https://pytest-recording.readthedocs.io/
[vcrpy]: https://vcrpy.readthedocs.io/
