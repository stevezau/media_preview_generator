---
title: Configuration & API Reference
heading: Configuration & API reference
description: Every Media Preview Generator setting, environment variable, path mapping and REST API endpoint, with defaults,
  request and response examples.
---

> [Back to Docs](README.md)

Install and setup: [Getting Started](getting-started.md). Using the app and troubleshooting:
[Guides & Troubleshooting](guides.md).

## Contents

- [Configuration priority](#configuration-priority)
- [Media servers](#media-servers)
- [Processing options](#processing-options)
- [Nodes](#nodes)
- [Environment variables](#environment-variables)
- [Webhook settings](#webhook-settings)
- [Intro & Credits](#intro--credits)
- [Plex loudness](#plex-loudness)
- [Plex voice activity](#plex-voice-activity)
- [Path mappings](#path-mappings)
- [REST API](#rest-api)
- [WebSocket events](#websocket-events)
- [Rate limiting](#rate-limiting)

---

## Configuration priority

`/config/settings.json` is the only source of configuration. On the first start, environment variables are copied into
it; after that, change settings in the web UI. [Infrastructure variables](#infrastructure-variables) are not copied and
apply on every start.

---

## Media servers

Add servers on the **Servers** page or with the [server endpoints](#multi-media-server-endpoints). Each is one entry in
the `media_servers` array of `settings.json`:

```json
{
  "id": "plex-household",
  "type": "plex",
  "name": "Household Plex",
  "url": "http://192.168.1.100:32400",
  "enabled": true,
  "auth": {"method": "token", "token": "..."},
  "verify_ssl": true,
  "timeout": 30,
  "libraries": [
    {"id": "1", "name": "Movies", "remote_paths": ["/data/movies"], "enabled": true, "kind": "movie"}
  ],
  "path_mappings": [{"remote_prefix": "/data", "local_prefix": "/media", "webhook_prefixes": []}],
  "exclude_paths": [],
  "output": {"plex_config_folder": "/plex"},
  "server_identity": "…",
  "markers": {"enabled": false, "library_ids": null},
  "loudness": {"enabled": false, "library_ids": null},
  "voice": {"enabled": false, "library_ids": null}
}
```

| Key | Notes |
|---|---|
| `type` | `plex`, `emby` or `jellyfin`. |
| `verify_ssl` | Default `true`. |
| `timeout` | Request timeout in seconds. Default `30`. |
| `libraries[].enabled` | The **Previews** switch for that library on the Libraries tab. |
| `path_mappings` | See [Path mappings](#path-mappings). |
| `exclude_paths` | Rules, each `{"value": "...", "type": "path"\|"regex"}`. See [Exclude paths](#exclude-paths). |
| `server_identity` | Plex `machineIdentifier` or Emby/Jellyfin `ServerId`, saved when a connection test succeeds. Routes webhooks when you have several servers of one type. |
| `markers` | See [Per-server settings](#per-server-settings-media_serversmarkers). |
| `loudness` | Plex only. See [Plex loudness](#plex-loudness). |
| `voice` | Plex only. See [Plex voice activity](#plex-voice-activity). |
| `health_dismissals` | Setup Health check ids you dismissed. Set through the `previews-readiness/dismiss` routes, not the server `PUT`. |

| `output` key | Servers | Default | Notes |
|---|---|---|---|
| `plex_config_folder` | Plex | none | Plex config folder as this container sees it. Must be an absolute path that exists, or the save is refused. |
| `chapter_thumbnails` | Plex | `false` | JSON boolean. **Servers → Edit → Processing → Chapter thumbnails**: adds chapter images to Previews jobs and updates Plex's database. Needs Plex Media Server 1.43.4 or newer and the local database or a Plex database node. See [Plex chapter thumbnails](guides.md#plex-chapter-thumbnails). |
| `adapter` | all | by server type | `plex_bundle`, `emby_sidecar` or `jellyfin_trickplay`. |
| `save_with_media` | Jellyfin | `true` | `false` writes trickplay into Jellyfin's config folder instead of next to the video. |
| `jellyfin_config_folder` | Jellyfin | none | Jellyfin's config folder as this container sees it. Used when `save_with_media` is `false`. |
| `webhook_public_url` | Plex | none | URL Plex posts to for the direct Plex webhook. Set by the register call. |

| Server | `auth.method` values | Extra fields |
|---|---|---|
| Plex | `token` (Plex sign-in produces it; stored as `auth.token`) | |
| Emby | `password`, `api_key` | `auth.user_id`, `auth.access_token` |
| Jellyfin | `password`, `quick_connect`, `api_key` | `auth.user_id`, `auth.access_token` |

`GET /api/settings` returns `plex_url`, `plex_token`, `plex_config_folder`, `selected_libraries`, `path_mappings` and
`exclude_paths` from the first Plex server. Write server settings through `/api/servers`.

### Exclude paths

Per server (`exclude_paths`), set in **Servers → Edit → Exclude paths**. Rules match the local path (after path
mapping). Whole-library jobs and webhooks skip matches.

| Type | Matches |
|---|---|
| Path prefix | Any file under this folder. `/mnt/media/archive` skips everything under it. |
| Regex | The full local path against the pattern. `.*\.iso$` skips ISO files. |

---

## Processing options

### Worker groups (`worker_groups`)

Edit in **Settings → Workers** or the setup wizard. See the [worker guide](guides.md#worker-groups-and-availability).

| Group field | Rules |
|---|---|
| `id` | Unique. Letters, digits, `_` and `-`. Up to 80 characters. Starts with a letter or digit. |
| `name` | 1-80 characters. |
| `enabled` | Boolean. A disabled group keeps its saved counts and provides no capacity. |
| `availability` | `{"mode":"always","windows":[]}` or `{"mode":"scheduled","windows":[...]}`. A scheduled group needs at least one window. |
| `availability.windows[]` | `days` (0 = Monday to 6 = Sunday, the day the window starts), `start` and `end` (`HH:MM`, different from each other). Up to 32 windows per group. App timezone. Overnight windows are allowed. |
| `members` | At least one member. One CPU member and one member per GPU on each machine. |

| Member field | Rules |
|---|---|
| `id` | Unique within the group. Same character rules as the group `id`. |
| `resource` | `cpu` or `gpu`. |
| `device` | GPU device identifier for a GPU member. `null` for CPU. |
| `count` | Integer 1-64. Remove the member to use zero. |
| `job_types` | At least one of `previews`, `intro_credits`, `loudness`, `voice`. GPU members can't take `loudness` or `voice`. |
| `node` | The `id` of a [node](#nodes) whose CPU or GPU runs these workers. Leave it out for this app's own devices. |

- Up to 64 groups. An empty list means no workers.
- Overlapping windows in one group form a union. Different groups and devices add their counts.
- A save is refused when the weekly peak would exceed 64 CPU workers or 64 GPU workers on one machine.

## Nodes

Other machines that run work, added on the **Nodes** page and stored in `settings.json["nodes"]`. See the
[nodes guide](guides.md#remote-nodes).

| Field | Rules |
|---|---|
| `id` | Set by the app. Worker group members (`node`) and Plex servers (`markers.plex.agent.node_id`) refer to it. |
| `node_uid` | The id the machine reported last. Set by the app, not posted. A Plex database node with another id refuses requests and writes nothing. |
| `name` | 1-80 characters, no line breaks, tabs or hidden characters. Unique: names that look the same (`Café`, `CAFÉ`) count as one. |
| `url` | `http` or `https` address, for example `http://nuc.lan:9494`. A trailing `/` is dropped and the scheme and host are lower-cased. `400` for a query string, fragment, user name, password or an unusable host name. Empty for a node that calls the app. |
| `connects` | `node` for a worker node that calls the app, `address` for any other node. Set by the app, not posted. |
| `key` | The node's `NODE_KEY`, or the key it made on first start. The app makes it for a node that calls the app. Up to 200 printable ASCII characters, no spaces. Never returned or logged. Posting `****`, or leaving it out, keeps the stored key. |
| `enabled` | Boolean. A paused node (`false`) is never checked and gets no work. |
| `path_mappings` | Up to 50 rows of `{"app_prefix", "node_prefix"}`: a folder as this app sees it (starts with `/`) and the same folder as the node sees it. |
| `added_at` | When the node was added. |

`nodes_revision` goes up by one on every change. A node a Plex server uses as its Plex database node can't be removed
(`409`, naming the server).

### A node's own settings

Environment variables of the node's container: this app's image started with `MODE=node`, or the
[Plex database node](#plex-marker-agent) image.

| Variable | Default | What it does |
|---|---|---|
| `MODE` | | `node` starts the app's image as a node. |
| `NODE_NAME` | the hostname | The name the node reports. Add node suggests it. |
| `APP_URL` | | Worker role only: the app's address, for example `http://192.168.1.10:8080`. The node calls the app there and listens only on `127.0.0.1`. |
| `NODE_CODE` | | The code from **Add node**, needed the first time with `APP_URL`. A code already used is ignored. |
| `NODE_ROLES` | `worker` | `worker`, `plex_db`, or both: `worker,plex_db`. |
| `NODE_KEY` | made on first start | For a node added by address: the key the app sends, 16-200 printable ASCII characters, no spaces. Without it the node makes one, keeps it in `/config/node.json` and prints it once in its log. |
| `NODE_HOST` | `0.0.0.0` | Listen address inside the container. `::` listens on IPv6 only. Not used with `APP_URL`. |
| `NODE_PORT` | `9494` | Listen port inside the container. Change the published port (`-p`) to match. |
| `NODE_TEMP_DIR` | `/tmp/mpg-node` | Where a worker node makes a folder for each file it is sent. Use a bigger or faster disk, or a volume in a read-only container. |
| `FILE__<NAME>` | | Sets `<NAME>` to the contents of the file it names (a Docker secret), for example `FILE__NODE_KEY=/run/secrets/node_key`. |
| `PUID` / `PGID` | `1000` | The user the node runs as. It must read your media and, for the Plex database role, own Plex's database. The Plex database image uses them only through its compose file; with `docker run`, use `--user <uid>:<gid>`. |
| `PLEX_CONFIG_DIR` | | Plex database role: Plex's config folder as the container sees it. |
| `CONFIG_DIR` | `/config` | The node's id, key and loudness undo record. Mount it so they survive an update. |
| `LOG_LEVEL` | `INFO` | How much the node logs. |

### Per-GPU tuning (gpu_config)

**Settings → Processing options → GPU device tuning**, one `gpu_config` entry per detected GPU. Worker counts belong to
worker groups.

| Field | Type | Description |
|-------|------|-------------|
| `device` | string | GPU device identifier, for example `/dev/dri/renderD128`. |
| `name` | string | Display name, for example "Intel UHD Graphics 630". |
| `type` | string | `nvidia`, `intel`, `amd`, `apple`. |
| `ffmpeg_threads` | int | **FFmpeg threads per worker**: CPU threads each GPU worker's FFmpeg may use. 0-32, `0` = no cap. Default `2`. |
| `enabled`, `workers` | | Ignored for allocation. Use worker groups. |

### Other processing settings

The top-level keys `POST /api/settings` accepts, besides `frame_reuse`, `markers` and the
[webhook keys](#webhook-settings). Other keys are ignored.

- `plex_url`, `plex_token`, `plex_verify_ssl`, `plex_config_folder`, `selected_libraries`, `path_mappings` and
  `exclude_paths` are written to the first Plex server.
- A `plex_url` with another scheme, host or port than the saved one needs `plex_token` in the same request.
- `plex_name` names that server when the save creates it or changes its URL.

| Setting | Settings page | Default | Description |
|---------|---------------|---------|-------------|
| `cpu_threads` | none | `1` | Total CPU workers, 0-64. Changes the one CPU member of the worker groups; `400` when several groups use CPU workers or the member shares a group. |
| `gpu_threads` | none | from worker groups | Total GPU workers, 0-64. Same rules as `cpu_threads`. |
| `incoming_job_priority` | Processing options → Job execution → Incoming job priority | `high` | Priority of jobs from webhooks and Recently added scans. `high`, `normal`, `low` (or `1`, `2`, `3`). |
| `loudness_nice_level` | Processing options → Job execution → Loudness analysis priority | `10` | How far loudness FFmpeg yields the CPU to previews and Intro & Credits. 0-19, `0` = same priority. Applies from the next file, on worker nodes too. |
| `webhook_retry_count` | Processing options → Retry policy → Retry count | `5` | Attempts for files a server hasn't indexed yet. 0-10, `0` = off. |
| `webhook_retry_delay` | Processing options → Retry policy → Initial retry delay | `30` | Base delay in seconds, 10-300. At 30, retries wait 1 min, 2 min, 5 min, 15 min, then 1 h. |
| `auto_requeue_on_restart` | Processing options → Restart recovery → Restart interrupted jobs | `true` | Resume jobs that were running or Pending when the app stopped. `false` marks them failed, delayed webhook jobs included. Jobs waiting for worker capacity come back either way. |
| `requeue_max_age_minutes` | Processing options → Restart recovery → Max restart age | `720` | Jobs last active more than this many minutes before the app stopped are marked failed instead. Downtime doesn't count. 5-1440. |
| `scan_workers` | Processing options → Library scanning → Files checked at once | `0` (Auto) | Files a full library job checks in parallel for an existing preview. `0` = `max(32, workers)`, otherwise 1-256. Lower it on a single spinning disk. |
| `thumbnail_interval` | Processing options → Thumbnails | `10` | Seconds between preview images, 1-60. |
| `thumbnail_quality` | Processing options → Thumbnails | `4` | 1-10, FFmpeg's `-q:v`: lower = better and larger. 2 is the best (1 is treated as 2). |
| `tonemap_algorithm` | Processing options → Thumbnails → HDR tone mapping | `hable` | `hable`, `reinhard`, `mobius`, `clip`, `gamma` or `linear`. |
| `routing_rules` | Processing options → Routing rules | `{"dolby_vision": true, "hdr": false}` | Which [routing rules](guides.md#routing-rules) are on. A POST can name some rules; the others keep their state. An unknown rule id or a non-boolean value returns `400`. |
| `selected_libraries` | Servers → Edit → Libraries | all | Plex library ids. The per-server `libraries[].enabled` switches take precedence. |
| `log_level` | Logging | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. |
| `log_rotation_size` | Logging → Rotation size | `10 MB` | Size at which the log file rotates, 1-100 MB. |
| `log_retention_count` | Logging → Retention | `5` | Rotated log files kept, 1-50. |
| `job_history_days` | Logging → Job history → Keep history for | `30` | Days finished jobs are kept, 1-365. |
| `config_backup_keep` | Backups → Backups to keep per file | `10` | Snapshots kept per config file, 1-100. |
| `config_backup_max_age_days` | Backups → Drop backups older than | `0` | Drop snapshots older than this many days, 0-365. `0` = off. |
| `exclude_paths` | Servers → Edit → Exclude paths | none | See [Exclude paths](#exclude-paths). |

`sort_by` is set per job or schedule (**Processing order**). A preview job or schedule with no value uses `newest`.

| `sort_by` | Order |
|---|---|
| `default` | Server order. |
| `newest` | Newest added to the library first. |
| `oldest` | Oldest added to the library first. |
| `random` | Shuffles the selected libraries and servers together. |

### Per-job media filters

**Start new job → Filter media** and scheduled **Whole library** jobs, for every job type. Stored in the job's or
schedule's `config`; the jobs endpoints for Intro & Credits, loudness and voice activity take them as `scan_filters`.

| Key | Type | Meaning |
|---|---|---|
| `added_filter` | string | `all` (default), `last_days` or `date_range`. |
| `added_last_days` | integer | Required for `last_days`. Positive. Counted from when each run starts. |
| `added_from`, `added_to` | `YYYY-MM-DD` | Required for `date_range`, `added_from` first. Both dates included, in the app's timezone. |
| `latest_seasons` | integer or `null` | TV only. Positive. The N most recent season numbers of each show in each selected library. Season 0 (Specials) is left out. `null` keeps all seasons. |
| `movie_year_from`, `movie_year_to` | integer or `null` | Movies only. Release years 1-9999, inclusive; either may be left out. |

- The added date is the server's catalog date (`addedAt` on Plex, `DateCreated` on Emby and Jellyfin).
- Filters combine with AND; latest seasons are chosen first. Items missing the metadata a filter needs are excluded, and
  the job log counts them.
- Webhooks, **Process a file or folder** and Recently added schedules ignore filters.
- Invalid values return `400`. Counts and years must be JSON integers.

### Frame reuse (`frame_reuse`)

Keeps extracted frames so a second server or webhook for the same file doesn't run FFmpeg again.
**Settings → Processing options → Frame cache across servers**. A POST can name some keys; the others keep their value.

| Field | Default | Description |
|-------|---------|-------------|
| `enabled` | `true` | Off keeps frames for 10 minutes only. |
| `ttl_minutes` | `60` | How long frames stay cached. Minimum 1. |
| `max_cache_disk_mb` | `2048` | Disk cap in MB; oldest entries go first. Minimum 64. |

Changing the thumbnail interval, quality or tone mapping extracts fresh frames on the next job. Previews already on disk
need **Regenerate**.

A file a GPU can't process tries your other GPUs, then the CPU
([GPU to CPU fallback](guides.md#automatic-gpu--cpu-fallback)).

---

## Environment variables

### Infrastructure variables (always active) <a id="infrastructure-variables"></a>

| Variable | Default | Description |
|----------|---------|-------------|
| `CONFIG_DIR` | `/config` | Folder for settings.json, auth and schedules. |
| `WEB_PORT` | `8080` | Web server port. |
| `PUID` | `1000` | User ID (Unraid: `99`). |
| `PGID` | `1000` | Group ID (Unraid: `100`). |
| `TZ` | Host | Timezone, for example `America/New_York`. |
| `UMASK` | `022` | Permission mask for the files the app and a node write, previews included. `002` makes them group-writable. |
| `CORS_ORIGINS` | `*` | Allowed CORS origins, comma-separated. |
| `HTTPS` | `false` | Set `true` when served over HTTPS, to mark session cookies secure. |
| `WEB_AUTH_TOKEN` | Auto-generated | A fixed access token. Overrides the token set in the wizard. |
| `AUTH_METHOD` | `internal` | `proxy`: [your reverse proxy signs users in](#reverse-proxy-sign-in-auth_methodproxy). `external`: [built-in sign-in off](#external-authentication-auth_methodexternal). |
| `AUTH_PROXY_SECRET` | none | Required with `AUTH_METHOD=proxy`: a random string of at least 32 characters that only your proxy sends. |
| `AUTH_PROXY_SECRET_HEADER` | `X-MPG-Proxy-Secret` | Header your proxy puts `AUTH_PROXY_SECRET` in. |
| `AUTH_PROXY_USER_HEADER` | `Remote-User` | Header your proxy puts the user name in. |
| `AUTH_PROXY_LOGOUT_URL` | none | Your proxy's sign-out page, for example `https://auth.example.com/logout`. With `proxy` or `external`, **Sign out** opens it. |
| `FLASK_SECRET_KEY` | Auto-generated | Session signing key, saved to `/config/flask_secret.key`. Set it only to keep a fixed key across rebuilds. |
| `LOG_FORMAT` | `pretty` | `json` writes one JSON object per line, for log shippers. |
| `PLEX_DATA_ROOT` | `/` | Refuses Plex config folders outside this folder. |
| `MEDIA_ROOT` | `/` | The same for media paths: manual jobs, the Inspector, media folder checks and webhook files. The folder picker still lists other folders. |
| `RATELIMIT_STORAGE_URL` | `memory://` | Backend for rate-limit counters. |
| `REQUESTS_CA_BUNDLE` | Built-in list | Certificate file trusted for every https connection instead of the built-in list, for your own certificate (a [node behind https](guides.md#a-node-behind-a-reverse-proxy), Plex, Emby or Jellyfin). Keep the public authorities in it. |
| `CONFIG_BACKUP_KEEP` | `10` | As `config_backup_keep`, until you set it in **Settings → Backups**. |
| `CONFIG_BACKUP_MAX_AGE_DAYS` | `0` | As `config_backup_max_age_days`, until you set it in **Settings → Backups**. |

For development only:

| Variable | Description |
|---|---|
| `DEV_RELOAD` | `true` starts gunicorn with live reload. |
| `MEDIA_PREVIEW_TEXTDET_MODEL`, `MEDIA_PREVIEW_TEXTREC_MODEL` | Paths of the credit text models (defaults `/app/models/ch_PP-OCRv4_det_infer.onnx`, `/app/models/latin_PP-OCRv5_rec_mobile.onnx`). |
| `MEDIA_PREVIEW_TEXTREC_SCRIPT_DIR` | Folder of the Chinese/Japanese and Korean models (default `/app/models`). Without them, credits are read in Latin script only. |
| `MEDIA_PREVIEW_VOICE_MODEL` | Path of the voice activity model. |

### Reverse proxy sign-in (AUTH_METHOD=proxy)

For a proxy with its own sign-in (Tinyauth, Authelia, Authentik) when port 8080 must stay reachable, for example for
Sonarr and Radarr webhooks. People coming through the proxy skip the access token sign-in; anyone reaching port 8080
directly still needs the token.

```yaml
environment:
  - AUTH_METHOD=proxy
  - AUTH_PROXY_SECRET=<output of: openssl rand -hex 32>
```

The proxy adds the secret to every request it forwards. With Caddy and Tinyauth:

```caddyfile
mpg.example.com {
    forward_auth tinyauth:3000 {
        uri /api/auth/caddy
        copy_headers Remote-User
    }
    reverse_proxy mpg:8080 {
        header_up X-MPG-Proxy-Secret {env.MPG_PROXY_SECRET}
    }
}
```

With nginx, add `proxy_set_header X-MPG-Proxy-Secret "<your secret>";` to the `location` that proxies to the app. If
your sign-in sends the user name in another header (Authentik: `X-authentik-username`), set `AUTH_PROXY_USER_HEADER`.

- A request is signed in only when it carries both the secret and a user header.
- The secret only proves a request came through your proxy. Your proxy must remove any user header the visitor sent and
  must not add the secret on paths it lets through without sign-in.
- The app refuses to start when `AUTH_PROXY_SECRET` is missing or shorter than 32 characters.
- Webhooks, the CSRF token and the access token for scripts work as usual (see [Authentication](#authentication)).
- [Reverse proxy](guides.md#reverse-proxy) lists the paths to let through without your proxy's sign-in.
- Set `AUTH_PROXY_LOGOUT_URL`, or **Sign out** leaves you signed in at the proxy, which signs you straight back in.

### External authentication (AUTH_METHOD=external)

For when a reverse proxy (Authelia, Authentik, Caddy Security, nginx basic auth) or a VPN (Tailscale, WireGuard) already
controls access. It turns the built-in sign-in screen off:

```yaml
environment:
  - AUTH_METHOD=external
```

- All browser and API requests count as signed in.
- Webhooks still need the webhook secret.
- Browser requests that change data still need the CSRF token, and scripts send the access token (see
  [Authentication](#authentication)).
- The setup wizard still runs on first start.
- **Sign out** opens `AUTH_PROXY_LOGOUT_URL` when set. Without it, sign out at your proxy or VPN.

> [!CAUTION]
> Use `AUTH_METHOD=external` only when a proxy or VPN already controls access. Anyone who can reach port 8080 has full
> access, including people who bypass your proxy. If that port has to stay open, use `AUTH_METHOD=proxy`.

### Variables copied on the first start

Copied into settings.json once. The Plex ones go to the Plex server's entry.

- `PLEX_URL`, `PLEX_TOKEN`, `PLEX_CONFIG_FOLDER`, `PLEX_VERIFY_SSL`, `PLEX_TIMEOUT` (10-3600)
- `PLEX_BIF_FRAME_INTERVAL` / `THUMBNAIL_INTERVAL`, `THUMBNAIL_QUALITY`, `TONEMAP_ALGORITHM`, `CPU_THREADS`
- `TMP_FOLDER`, `LOG_LEVEL`
- `PLEX_VIDEOS_PATH_MAPPING`, `PLEX_LOCAL_VIDEOS_PATH_MAPPING` (see [Path mappings](#path-mappings))
- `GPU_SELECTION`, `GPU_THREADS`, `FFMPEG_THREADS`, `PLEX_LIBRARIES` seed the GPU list, worker groups, per-GPU
  `ffmpeg_threads` and library selection. They log a warning at startup.

`REGENERATE_THUMBNAILS`, `SORT_BY`, `NICE_LEVEL` and `FALLBACK_CPU_THREADS` have no effect.

---

## Webhook settings

**Automation → Triggers**. Setup: [Webhook Integration](guides.md#webhook-integration).

| Setting | Default | Description |
|---------|---------|-------------|
| `webhook_enabled` | `true` | Turns webhook processing on or off. |
| `webhook_delay` | `60` | Seconds before a webhook job starts. Slider 10-300, API 1-3600. A [`delay` URL parameter](#webhook-delay-parameter) overrides it. |
| `webhook_secret` | empty | Secret for webhook authentication; the access token is used when empty. Registering the Plex webhook makes one. In `POST /api/settings`, `null` removes it and an empty string or `****` keeps it. It can't equal the access token. |
| `webhook_retry_count`, `webhook_retry_delay` | `5`, `30` | See [Other processing settings](#other-processing-settings). |

- The direct Plex webhook (`/api/webhooks/server/{server_id}`) needs Plex Pass on the server-owner account. Its public URL
  is that server's `output.webhook_public_url`, set by `POST /api/settings/plex_webhook/register`.
- Paths outside each server's enabled libraries are ignored.
- A Recently added scan is a schedule: **Automation → Schedules**, **Files → Recently added** (see
  [Schedules endpoints](#schedules-endpoints)).

> [!IMPORTANT]
> The direct Plex webhook and Recently added schedules trigger only on new library items. They don't detect an in-place
> file upgrade, because Plex keeps the same item when Sonarr or Radarr replaces a file. Use the Sonarr and Radarr webhooks
> (with `On Upgrade`) for that.

---

## Intro & Credits

Writes intro and credits markers to Plex, Jellyfin and Emby. Off by default. Setup, how results are decided and
troubleshooting: [Intro & Credits guide](guides.md#intro--credits).

### Global settings (`settings.json["markers"]`)

**Settings → Intro & Credits**.

```json
{
  "detect": {"intro": true, "credits": true, "recap": false},
  "credits_window": {"tv_s": null, "movie_s": null},
  "sources": [
    {"id": "chapters", "enabled": true},
    {"id": "theintrodb", "enabled": false, "api_key": ""},
    {"id": "introdb", "enabled": true},
    {"id": "skipdb", "enabled": true},
    {"id": "season_audio", "enabled": true},
    {"id": "credits_text", "enabled": true},
    {"id": "server_markers", "enabled": true}
  ]
}
```

| Key | Type | Default | Notes |
|---|---|---|---|
| `detect.intro` | bool | `true` | TV episodes only. |
| `detect.credits` | bool | `true` | TV episodes and movies. |
| `detect.recap` | bool | `false` | Only Jellyfin's player has a Skip Recap button. |
| `credits_window.tv_s`, `.movie_s` | int or `null` | `null` | **Advanced → Where to look for credits**: seconds from the end that on-screen text is searched. `tv_s` for TV episodes, `movie_s` for movies and unknown files. `null` (Automatic: at least the last 450 s of an episode, 900 s of a movie, or the last tenth of a longer file) or `300`, `600`, `900`, `1200`, `1800`. Anything else returns `400`. A key left out is Automatic. Changing it decides files again. See [where it looks](guides.md#where-to-look-for-credits). |
| `sources` | array | see above | In checking and precedence order. |
| `sources[].id` | string | | `chapters`, `theintrodb`, `introdb`, `skipdb`, `season_audio`, `credits_text` or `server_markers`. See [Sources](guides.md#sources-and-the-publish-rule). |
| `sources[].enabled` | bool | `true` | `theintrodb` is `false` by default. |
| `sources[].api_key` | string | `""` | `theintrodb` only, optional. Returned as `****`; posting `****` keeps it. Never logged. |
| `sources[].share` | bool | `false` | `theintrodb` only. Sends this app's markers to TheIntroDB under your key. Needs a key and the source on. |
| `sources[].share_mode` | string | `"sure"` | `theintrodb` only. `sure`: times from chapters in the file (after 24 hours) and times you set. `mine`: only times you set in the Inspector. |

A partial post merges over the stored block. To redo older results after an update, see
[After an upgrade, will files be redone?](faq.md#after-an-upgrade-will-files-be-redone)

### Per-server settings (`media_servers[].markers`)

**Servers → Edit → Processing → Intro & Credits**. `library_ids` is the **Intro & Credits** column of the Libraries tab.

```json
{
  "enabled": false,
  "library_ids": null,
  "plex": {"db_write_confirmed_at": null, "on_plex_redetect": "restore", "agent": {"enabled": false, "node_id": null}}
}
```

An Emby server's block has `"emby": {"on_emby_redetect": "restore"}` in place of `plex`.

| Key | Type | Default | Notes |
|---|---|---|---|
| `enabled` | bool | `false` | On Plex, `true` needs `plex.db_write_confirmed_at` set already or in the same request (`400` otherwise). |
| `library_ids` | array of strings or `null` | `null` | `null` = every library except sports libraries ("sport" or "sports" in the name) and Plex Photo libraries. Photo libraries are always skipped. |
| `plex.db_write_confirmed_at` | ISO-8601 or `null` | `null` | Set when you accept "Send intro & credits markers to Plex?". To revoke, send `enabled: false` in the same `PUT`; clearing it alone returns `400`. |
| `plex.on_plex_redetect` | `"restore"` or `"keep_plex"` | `"restore"` | **When Plex has its own markers.** `restore` ("Use this app's markers") writes over them. `keep_plex` ("Keep Plex's") keeps them, per type. A marker you adjust or lock in the Inspector is written either way. |
| `emby.on_emby_redetect` | `"restore"` or `"keep_emby"` | `"restore"` | **When Emby has its own markers.** The same, through the Media Preview Bridge for Emby plugin. |
| `plex.agent.enabled` | bool | `false` | **Edit → Connection → Plex database.** `true`: the node in `node_id` opens this Plex's database, for Intro & Credits, chapter thumbnails, loudness, voice activity and Library Health counts. Needs `node_id` (`400`). |
| `plex.agent.node_id` | string or `null` | `null` | A node `id` from [`nodes`](#nodes). A newly chosen node must exist and, once it has answered, have its Plex database role on (`400`). |

### Plex database node <a id="plex-marker-agent"></a>

For a Plex on another machine: the container (`nodes/plex-db/`, image `ghcr.io/stevezau/plex-marker-agent`,
[README](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/plex-db/README.md)), the
[Windows program](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/windows/README.md) or the
[macOS program](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README.md). It takes
[a node's own settings](#a-nodes-own-settings), plus:

| Variable | Notes |
|---|---|
| `AGENT_TOKEN` | Used when `NODE_KEY` isn't set. |
| `AGENT_PORT` | Used when `NODE_PORT` isn't set. |
| `PLEX_CONFIG` | Compose only, required. Plex's config folder on the node's host, mounted at `/plex`. |
| `AGENT_BIND` | Compose only. Host address to publish on. Default `0.0.0.0`. |

### Jobs

Intro & Credits jobs have `kind` `intro_credits` and share the queue, priorities, pause and cancel of other jobs
([Jobs endpoints](#jobs-endpoints)). The job's `config` holds:

| Key | Type | Notes |
|---|---|---|
| `kind` | `"intro_credits"` | |
| `source` | string | `manual`, `schedule`, `inspector`, `inspector_season`, `season`, `reconcile`, `recently_added`, `results_versions`, or a webhook source (`sonarr`, `radarr`, `plex`, `retry`, and so on). |
| `libraries` | `[{"server_id", "library_id"}]` | Empty with no `file_paths` = every library Intro & Credits goes to. |
| `file_paths` | array of strings | Files or folders instead of libraries. |
| `follows_job_id` | string or `null` | The Recently added preview job this one follows. |
| `force` | bool | Re-detect decided files, asking every source again. |
| `redo_older` | bool | Redo only what an earlier version of this app made and the installed version can change. |
| `server_id` | string | Publish to this server only. |
| `retry_attempt` | int | Which retry (from 1). |
| `verify` | bool | A [delayed check](guides.md#checking-the-servers-still-show-them) of replaced files. |
| `reconcile` | bool | A [Check servers](guides.md#check-servers) job. |
| `retry_not_before` | ISO-8601 | When a Pending retry or verify job is due. Survives a restart. |
| `retry_wait_left_s` | number | Seconds a waiting job has left while everything is paused. The countdown goes on after the pause. |
| `retry_held_until` | ISO-8601 | When a job whose countdown a pause stopped is due, if later than `retry_not_before`. |
| `paused_by_schedule` | bool | A schedule's stop time paused it; the schedule's next start, **Run now** or **Resume** continues it. |

Retries use `webhook_retry_count` and `webhook_retry_delay` ([Webhook follow-ups](guides.md#webhook-follow-ups)).
[Check servers](guides.md#check-servers) runs daily at 04:30 by default, or on
`POST /api/markers/reconcile`.

### Outcome keys

Per-file outcomes, in the job's Files panel and progress breakdown:

| Key | Label | Meaning |
|---|---|---|
| `markers_published` | Markers written | The job changed what at least one server shows. |
| `markers_up_to_date` | Up to date | Every enabled server already showed these markers. |
| `markers_waiting` | Waiting | A server hasn't indexed the file yet, Plex didn't answer its Plex Pass check, or the Plex database node is down or paused. |
| `markers_none` | No markers found | Nothing found or confirmed. The server row says why. |
| `markers_no_owners` | No server with Intro & Credits on | No such server holds this file. |
| `skipped_file_not_found` | Not found | The file isn't on disk. |
| `skipped_source_gone` | Gone from disk | A newer file replaced it. No retry. |
| `markers_skipped` | Skipped | No owning server can take markers now ([capability states](guides.md#troubleshooting-intro--credits)), or the file is an extra. |
| `failed` | Failed | Processing failed. |
| `partly_failed` | Partly failed | One server has the markers and another failed. |

Server rows use `markers_written`, `markers_up_to_date`, `markers_skipped`, `markers_waiting`, `markers_none` and
`failed`.

Extras are never checked: files ending `-trailer`, `-featurette`, `-behindthescenes`, `-deleted`, `-interview`, `-scene`,
`-short`, `-other` or `-sample`, or directly inside a folder named `Trailers`, `Featurettes`, `Extras`,
`Behind The Scenes`, `Deleted Scenes`, `Interviews`, `Scenes`, `Shorts`, `Other` or `Samples`.

### Decided-by counts

`progress.marker_sources` on an Intro & Credits job (`GET /api/jobs/{id}` and the `job_progress` event) counts files by
deciding source, per marker type. `null` on other jobs and until the first file finishes. The Dashboard shows it as
**Decided by**.

```json
{"intro": {"chapters": 40, "theintrodb+skipdb": 6}, "credits": {"credits_text": 9, "theintrodb+server_markers": 3}}
```

Several sources are joined with `+` in your source order; your own marker is `user`.

`progress.cpu_fallback_files`, on any job, counts files run on the CPU because a GPU failed.

### Intro & Credits endpoints

All need the access token or a signed-in session. From a browser, `POST` and `DELETE` also need the CSRF token
([Authentication](#authentication)). `503` means the config directory isn't writable.

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/markers/jobs` | Start an Intro & Credits job. |
| GET | `/api/markers/servers/{server_id}/status` | A server's Intro & Credits status (Edit tab). |
| GET | `/api/markers/sources/usage` | Today's online lookups per source. |
| GET | `/api/markers/item` | Inspector data for one file (see also [Inspector endpoints](#inspector-endpoints)). |
| POST | `/api/markers/item/redetect` | Re-run Intro & Credits for one file. |
| POST | `/api/markers/item/use-ours` | Send this app's markers for one file to every server, or stop. |
| POST | `/api/markers/item/forget` | Clear everything found for one file and read it again. |
| POST | `/api/markers/item/remove-server-markers` | Delete Plex's own markers for one file, then read it again. |
| POST | `/api/markers/item/markers` | Save, lock and publish your own markers for one file. |
| DELETE | `/api/markers/item/markers` | Unlock marker types of one file. |
| GET | `/api/markers/season` | Inspector Season view data. |
| POST | `/api/markers/season/publish` | Start a job for one season. |
| GET | `/api/markers/sources/local` | Whether season audio matching and on-screen credit text can run here. |
| POST | `/api/markers/reconcile` | Start Intro & Credits · Check servers. |

The Edit tab's Install and Update buttons for Jellyfin and Emby call `POST /api/servers/{id}/install-plugin`
([Servers endpoints](#multi-media-server-endpoints)).

#### POST /api/markers/jobs

**Body:** `libraries` (`[{"server_id", "library_id"}]`) or `file_paths` (inside `MEDIA_ROOT`); neither = every library
Intro & Credits goes to. Optional: `priority` (`1`-`3` or `high`/`normal`/`low`, default `low`), `force`, `redo_older`,
`library_name` (job title), `scan_filters` ([media filters](#per-job-media-filters)).

**Response:** `201` with the job. `400` for an invalid body (including both `libraries` and `file_paths`), `503`.

#### GET /api/markers/servers/{server_id}/status

**Query:** `refresh=1` (optional) asks again instead of using a cached answer.

| Response field | Meaning |
|---|---|
| `server_id`, `server_type`, `enabled`, `settings` | The server and its stored block. A Plex node's key appears only as `agent.has_token`; `agent` also has `node_name` and `url`. |
| `capability` | `{state, message, details, warning}`, checked as if Intro & Credits were on. |
| `can_show` | Marker types this server type can display. |
| `libraries` | Each with `id`, `name`, `kind`, `default_selected`. |

`capability.state`: `ready`, `disabled`, `needs_confirmation`, `needs_plugin`, `plugin_outdated`, `needs_pass`,
`needs_local_db`, `agent_unavailable`, `needs_plex_detection_once`, `unsupported_schema`, `unreachable`, `misconfigured`
or `unknown`. `warning` is set when a ready Plex couldn't confirm Plex Pass (jobs then wait). On Emby, `details` has
`catalog_listed` (with `needs_plugin`) and `intro_skip_registered` (whether Emby Premiere lets viewers skip intros).

`404` unknown server; `500` when the status can't be built.

#### GET /api/markers/sources/usage

**Response:** `200` with `{source_id: {day, used, limit, remaining, has_key, low_priority_exhausted, resets_at}}` for
`theintrodb`, `introdb` and `skipdb`, plus `sharing`: `{sent_today, waiting, already_there}` for TheIntroDB.

- `has_key` matters only for `theintrodb`; the key is never returned.
- `low_priority_exhausted`: a LOW priority lookup would be refused now.
- `resets_at`: ISO 8601 UTC time the daily limit resets, or `null`.

#### GET /api/markers/item

**Query:** `path` (a file inside a server library), or `server_id` and `item_id`, optionally `version_file` (the version's
file as a search result gave it; needed for Plex, where versions share an id). Without `version_file`, a Plex item with
several versions opens the first one on this disk.

| Response field | Meaning |
|---|---|
| `known`, `canonical_path`, `duration_ms`, `is_movie` | The file. |
| `use_ours` | This app's markers are sent to every server for this file. |
| `decisions` | By type: `status`, `reason`, `markers` (`type`, `start_ms`, `end_ms`, `decided_by`, `locked`, `locked_at`), `proposed`, `shortened_by`. |
| `max_credits_sections` | Credits sections one file can hold. |
| `share_max_ms` | `{type: ms}`: the longest section of each type TheIntroDB takes. |
| `evidence` | Rows: `source`, `origin`, `type`, `start_ms`, `end_ms`, `confidence`, `detail`, `fetched_at`, `label`, `stale`, `verdict`. |
| `sharing` | `null` when sharing is off, else `{type: {status, at, detail, resets_at}}`. |
| `servers` | One row per owning server (below). |

Each `servers` row has `server_id`, `server_name`, `server_type`, `markers_enabled`, `capability_state`, `can_show`,
`current` (read live), `published` (what this app wrote), `duration_ms`, `keeps_server_markers`, `publish_status`,
`publish_message`, `item_status`, `plan`, `plan_reason`, `version_count` and `error`.

`plan` is `will_add`, `will_replace`, `will_remove`, `up_to_date`, `waiting`, `keeps_plex`, `keeps_emby`, `not_enabled`,
`nothing_to_publish` or `unknown`.

Errors:

- `400`: path not in a server library, incomplete query, or `item_id` not shaped like that server's ids (a Plex rating
  key is digits only, for example `42`).
- `404`: unknown server, or no file on this app's disk; `"reason": "version_not_here"` when the version asked for isn't
  available.
- `409`: the server is disabled. `500`: the data can't be built.

#### POST /api/markers/item/redetect

**Body:** `{"path"}`. **Response:** `202` `{"job_id"}`: a HIGH priority, forced, single-file job (or the one already
pending or running). `400` when the path isn't in a server library; `503`.

#### POST /api/markers/item/use-ours

**Body:** `{"path", "on": true|false}`. **Response:** on: `202` `{"use_ours": true, "job_id"}`. Off: `200`
`{"use_ours": false}`; markers already written stay until replaced. `400`, `409` (file never checked, or a job is working
on it while turning on), `503`.

#### POST /api/markers/item/forget

Clears everything found for one file, locked markers included; the **use this app's markers** choice is kept.

**Body:** `{"path"}`. **Response:** `202` `{"job_id"}`. `400`, `409`, `503`.

#### POST /api/markers/item/remove-server-markers

**Body:** `{"path", "server_id"}`; without `server_id`, every Plex server that has the file. Markers this app sent stay.

**Response:** `202` `{"job_id", "results": [{"server_id", "server_name", "removed", "message"}]}`; `job_id` is `null` when
nothing was removed. `400`, `409` (never checked, a job is working on it, or every server failed), `503`.

#### POST /api/markers/item/markers

Saves your markers, locks them and publishes to every owning server inside the request.

**Body:** `path`, or `server_id` + `item_id` (and `version_file`), plus `markers`, a non-empty list:

```json
{
  "path": "/media/tv/Show/Season 1/Show - S01E02.mkv",
  "markers": [
    {"type": "intro", "start_ms": 30000, "end_ms": 92000},
    {"type": "credits", "start_ms": 1320000, "end_ms": null}
  ]
}
```

`type` is `intro`, `credits`, `recap` or `preview`. Times are whole milliseconds, inside the file, end after start.
`end_ms` `null` or left out runs to the end of the file (an end up to 2 s past it is clamped).

**Response:** `200`:

```json
{
  "canonical_path": "/media/tv/Show/Season 1/Show - S01E02.mkv",
  "duration_ms": 1440000,
  "markers": {
    "intro": [{"start_ms": 30000, "end_ms": 92000, "decided_by": ["user"], "locked": true, "locked_at": "2026-09-21T10:15:02+00:00"}]
  },
  "servers": [
    {"server_id": "plex-default", "server_name": "Plex", "server_type": "plex", "result": "written", "message": "…",
     "can_show": ["intro", "credits"], "cant_show": [], "notes": [], "replaced_own": []}
  ],
  "queued_job_id": null
}
```

| Field | Meaning |
|---|---|
| `markers` | Every stored marker of the file, by type. |
| `servers[].result` | `written`, `unchanged`, `waiting`, `failed`, `not_enabled` or `nothing_to_publish`. |
| `can_show`, `cant_show` | What the server type displays, and the saved types it can't (Plex and Emby take no recap or preview). |
| `notes` | Per-field notes. On Emby before 4.11.0.14 an edited credits end is published start-only. |
| `replaced_own` | Types where your lock replaced markers that server is set to keep. |
| `queued_job_id` | The job that retries `waiting` or `failed` servers, or `null`. |

**Errors:**

- `400`: a body that can't be saved, a path outside every library, or a type no enabled server can show.
- `404`: unknown server or item.
- `409`: the server is off, or `"reason"` `no_marker_owner`, `not_analysed` or `file_changed`.
- `503`.

#### DELETE /api/markers/item/markers

Drops your lock. Servers keep your times until the next job decides those types again.

**Body:** the file as above, plus `types` (`intro`, `credits`, `recap`, `preview`):
`{"path": "/media/tv/Show/S01E02.mkv", "types": ["intro"]}`.

**Response:** `200` with `canonical_path`, `unlocked`, `markers` (what remains) and `decisions`
(`{type: {status, reason}}`). `400`, `404`, `503` as above; `409` when the server is off or the file was never analysed.

#### GET /api/markers/season

**Query:** `path`, any episode of the season. No server is contacted.

| Response field | Meaning |
|---|---|
| `folder`, `show`, `season` | Season folder, show name, `"Season N"` or `"Specials"`. |
| `servers` | Enabled servers holding the episode: `server_id`, `server_name`, `server_type`, `markers_enabled`. |
| `episodes` | The season's episodes (at most the 40 nearest in a flat folder, extras left out). |
| `counts` | `episodes`, `total_episodes`, `ready` (episodes with a decided marker, which Publish sends). |

Each episode has `path`, `name`, `episode` (`"E01"`), `known`, `duration_ms`, `intro` and `credits`
(`{status, reason, markers, proposed}`), `evidence` (`[{source, label}]`) and `servers` (`{server_id: {state, message}}`;
`state` is `ok`, `none`, `waiting`, `failed`, `skipped` or `off`).

`400` when the path isn't in a server library or isn't a TV episode; `500` when the view can't be built.

#### POST /api/markers/season/publish

**Body:** `{"path"}`, any episode of the season.

**Response:** `202` `{"job_id"}`: a NORMAL priority job for the episodes the Season view lists (or the same Publish
already pending or running). `400` when the path isn't a TV episode in a server library; `503`.

#### GET /api/markers/sources/local

**Response:** `200`
`{"season_audio": {"available", "ffmpeg", "message"}, "credits_text": {"available", "message"}}`.

- `season_audio` needs an ffmpeg with the chromaprint muxer (in the amd64 image, not the arm64 one). `ffmpeg` is the
  binary found, or `null`.
- `credits_text` needs ONNX Runtime, OpenCV and the text models.
- `message` says why a source isn't available. `available: null` means the check itself failed.

#### POST /api/markers/reconcile

**Body:** optional `{"priority"}` (`1`-`3` or `high`/`normal`/`low`, default `low`).

**Response:**

- `202` `{"job_id", "already_queued"}`, plus `"paused": true` when the job already there is paused.
- `200` `{"job_id": null, "reason": "Intro & Credits is off on every server"}`.
- `400` for a bad body or priority; `503`.

---

## Plex loudness

Runs on CPU worker groups and writes to Plex ([Plex loudness](plex-loudness-normalization.md)). Turn it on per server in
**Servers → Edit → Processing → Loudness**.

### Per-server settings (`media_servers[].loudness`)

| Key | Type | Notes |
|---|---|---|
| `enabled` | bool | Default `false`. Needs Plex Media Server 1.43.4 or newer with its database on this machine, or a Plex database node (`markers.plex.agent`, version 1.3.0 or newer). |
| `library_ids` | array of strings or `null` | `null` = every movie and TV library. Other library types are refused. |

### Jobs

Loudness jobs have `kind` `loudness` and share the queue, priorities, pause and cancel
([Jobs endpoints](#jobs-endpoints)). `config` holds `kind`, `source`, `libraries` (empty with no `file_paths` = every
library loudness goes to), `file_paths` and `server_id` when pinned to one server.

| Outcome | Meaning |
|---|---|
| `loudness_written` | A track was analysed and stored, or the item was marked analysed. |
| `loudness_up_to_date` | Plex already has it, or the file has no audio track. |
| `loudness_no_owners` | No Plex server with loudness on has the file in a chosen library. |
| `loudness_not_in_library` | Plex hasn't added the file yet. A retry job checks again. |
| `loudness_waiting` | Plex's database couldn't be written just then. A retry job checks again. |
| `loudness_skipped` | A trailer or other extra. |
| `skipped_file_not_found` | The file isn't on disk. A retry job checks a webhook's file again. |
| `skipped_source_gone` | A newer file replaced it, or an import webhook said it was deleted. No retry. |
| `failed` | A track couldn't be analysed or written (the reason names it). |
| `partly_failed` | One Plex server has the loudness and another failed. |

### Plex loudness endpoints

| Method | Path | Notes |
|---|---|---|
| POST | `/api/loudness/jobs` | Start a job. Body: `libraries` or `file_paths` (inside `MEDIA_ROOT`), `priority` (1-3 or high/normal/low, default low), `library_name`, `scan_filters` ([media filters](#per-job-media-filters)), `sort_by` (`default`, `newest`, `oldest` or `random`; default `default`), `redo_older` (only files an earlier version of this app wrote). `201` with the job. `400` invalid body, `503` config not writable. |

---

## Plex voice activity

Runs on CPU worker groups and writes to Plex ([Plex voice activity](plex-subtitle-auto-sync.md)). Turn it on per server
in **Servers → Edit → Processing → Voice activity**.

### Per-server settings (`media_servers[].voice`)

| Key | Type | Notes |
|---|---|---|
| `enabled` | bool | Default `false`. Same Plex requirements as [loudness](#plex-loudness). |
| `library_ids` | array of strings or `null` | `null` = every movie and TV library. Other library types are refused. |

### Jobs

Voice activity jobs have `kind` `voice`, share the queue and hold the same `config` keys as a loudness job.

| Outcome | Meaning |
|---|---|
| `voice_written` | Stored for at least one part of the file. |
| `voice_up_to_date` | Plex already has it for every part, or the file has no audio track. |
| `voice_no_owners` | No Plex server with voice activity on has the file in a chosen library. |
| `voice_not_in_library` | Plex hasn't added the file yet. A retry job checks again. |
| `voice_waiting` | Plex's database couldn't be written just then. A retry job checks again. |
| `voice_skipped` | A trailer or other extra. |
| `skipped_file_not_found` | The file isn't on disk. A retry job checks a webhook's file again. |
| `skipped_source_gone` | A newer file replaced it, or an import webhook said it was deleted. No retry. |
| `failed` | The audio couldn't be analysed or stored (the reason says why). |
| `partly_failed` | One Plex server has the voice activity and another failed. |

### Plex voice activity endpoints

| Method | Path | Notes |
|---|---|---|
| POST | `/api/voice/jobs` | Start a job. Same body and responses as `/api/loudness/jobs`. |

---

## Path mappings

> [!IMPORTANT]
> Add a path mapping when your media server sees files at a different path than this container does. Without it jobs
> report the files as not found.

Each server has its own list. **Servers → Edit → Path mappings**:

| Field | API key | Meaning |
|---|---|---|
| Path on the server | `remote_prefix` | The folder the media server reports, for example `/data`. |
| Path in this app | `local_prefix` | The folder this app uses for the same files, for example `/mnt/data`. |
| Path on Apps (Sonarr, Radarr, Webhooks) | `webhook_prefixes` | Only when Sonarr, Radarr or Tdarr use another path than the media server. Otherwise blank. |

Add one row per root (for example one per disk). **Apply to all servers** replaces every other server's list with this
one, after asking; an empty list clears theirs.

### Set up a mapping

<a id="find-your-paths"></a>

Find the two sides:

- Plex: Settings → Libraries → Edit → Folders.
- Emby and Jellyfin: Dashboard → Libraries → Edit → Folders.
- This container: your `-v` volume mounts.

The seed variables `PLEX_VIDEOS_PATH_MAPPING` and `PLEX_LOCAL_VIDEOS_PATH_MAPPING` only apply on the first start.

### A server with several roots (for example mergerfs)

The server has `/data_disk1` and `/data_disk2`, while Sonarr and Radarr see `/data`: add one row per server root, each
with the same **Path in this app**, and put `/data` in **Path on Apps** on one of them.

### Examples

| Situation | Path on the server | Path in this app | Path on Apps |
|-----------|----------------|------------------|--------------|
| Different paths in Docker | `/data` | `/mnt/data` | blank |
| Multiple disks, Sonarr sees one path | `/data_disk1` | `/data` | `/data` |
| Same (second disk) | `/data_disk2` | `/data` | blank |

---

## REST API

Every endpoint needs the access token, except these:

| Endpoint | Purpose |
|---|---|
| `GET /api/health` | Health check: `{"status": "healthy"}`. |
| `GET /api/setup/status` | Whether setup is complete. |
| `GET /api/auth/status` | Whether this session is signed in, and the sign-in method. |
| `POST /api/auth/login` | Sign in with `{"token": "..."}`. |
| `POST /api/auth/logout` | End this browser's session. |

Webhook receivers (`/api/webhooks/...`) take the webhook secret or the access token (see
[Webhook endpoints](#webhook-endpoints)). Until the setup wizard is finished, most setup, settings, Plex sign-in,
server, worker-group, system and log-history routes also answer without a token.

### Authentication

Send the access token in one of these headers:

```bash
curl -H "X-Auth-Token: YOUR_TOKEN" http://localhost:8080/api/jobs
curl -H "Authorization: Bearer YOUR_TOKEN" http://localhost:8080/api/jobs
```

Find your token in [Access token](getting-started.md#authentication-token), or set a fixed one with `WEB_AUTH_TOKEN`.
A wrong or missing token gets `401 {"error": "Authentication required"}`.

A request that uses a signed-in browser session instead of a token header must send the CSRF token on every `POST`,
`PUT`, `PATCH` and `DELETE`: the value of `<meta name="csrf-token">`, sent as the `X-CSRFToken` header. This also
applies with `AUTH_METHOD=external` or `proxy`, and during setup. Webhook receivers never need it. A missing or stale
token gets `400`:

```json
{"error": "This page's security token is missing or out of date. Reload the page and try again. Scripts: send the access token in an Authorization: Bearer or X-Auth-Token header instead."}
```

- A session request marked as coming from another origin (`Sec-Fetch-Site` other than `same-origin` or `none`) is
  refused even with a valid CSRF token.
- A browser session lasts up to 7 days after its last visit.
- **Sign out** (`POST /logout`) ends this browser's session only.
- Changing the access token signs out every browser. The browser that sets the token in the setup wizard, or restores a
  full backup, stays signed in.

### Setup & settings endpoints

#### GET /api/setup/status

No token needed. Returns `configured`, `setup_complete`, `current_step` and `plex_authenticated`.

#### Wizard state and completion

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/setup/state` | `{"step": 2, "data": {...}}`. |
| POST | `/api/setup/state` | Save wizard progress. Body `{"step": 2, "data": {...}}`. `400` for a bad value. |
| POST | `/api/setup/complete` | Mark setup complete. Returns `{"success": true, "redirect": "/"}`. |
| POST | `/api/setup/skip` | Finish setup without adding a server. |

#### POST /api/setup/preview-file-path

Checks one file against draft path mappings without saving or starting anything.

```json
{
  "path": "/server/media/Movies/Example.mkv",
  "path_mappings": [
    {"remote_prefix": "/server/media", "local_prefix": "/media", "webhook_prefixes": []}
  ]
}
```

`path_mappings` is optional. `plex_prefix` is another name for `remote_prefix`. Windows drive and UNC source paths can
be mapped. The result must stay within `MEDIA_ROOT`, symlinks included.

`200` returns `input_path`, `local_path`, `mapping_applied`, `exists`, `is_file` and `readable` (read access only, not
video validity). A missing file is a valid result. `400` with `error` for an invalid path or mapping, or a path outside
`MEDIA_ROOT`. Limits: 4,096 characters per path, 100 mapping rows, 100 webhook aliases per row, no `..` segments or
NUL characters.

#### GET /api/setup/token-info

| Field | Type | Description |
|-------|------|-------------|
| `env_controlled` | boolean | `true` when `WEB_AUTH_TOKEN` sets the token. |
| `token` | string | `****` and the last four characters. `****` alone for a token under 12 characters. |
| `token_length` | number | Length of the token. |
| `source` | string | `"environment"` or `"config"`. |
| `generated` | boolean | `true` while the token is the one the app made on first start. |
| `auth_method` | string | `"internal"`, `"proxy"` or `"external"` (`AUTH_METHOD`). |

#### POST /api/setup/set-token

Body `{"token": "...", "confirm_token": "..."}`. Returns `{"success": true}`, or `400`
`{"success": false, "error": "..."}`:

- `Access tokens do not match.`
- `The access token must be text.`
- `Token must be at least 8 characters long.`
- `New token must be different from the current one.`
- `Token is controlled by WEB_AUTH_TOKEN environment variable and cannot be changed.`
- `Couldn't save the access token to ...`

#### GET /api/settings

Current settings. Secrets are masked as `"****"`. Fields:

- Plex, from the first Plex server: `plex_url`, `plex_token`, `plex_name`, `plex_verify_ssl`, `plex_config_folder`,
  `selected_libraries`, `path_mappings` (`remote_prefix`, `local_prefix`, `webhook_prefixes`), `exclude_paths`.
- Workers: `gpu_config` (`device`, `name`, `type`, `enabled`, `workers`, `ffmpeg_threads`), `gpu_threads`,
  `cpu_threads`, `scan_workers`, `worker_groups`, `worker_groups_revision`.
- Processing: `thumbnail_interval`, `thumbnail_quality`, `tonemap_algorithm`, `routing_rules`, `frame_reuse`
  (`enabled`, `ttl_minutes`, `max_cache_disk_mb`), `markers`.
- Logs, jobs and backups: `log_level`, `log_rotation_size`, `log_retention_count`, `job_history_days`,
  `auto_requeue_on_restart`, `requeue_max_age_minutes`, `loudness_nice_level`, `config_backup_keep`,
  `config_backup_max_age_days`.
- Webhooks: `webhook_enabled`, `webhook_delay`, `webhook_retry_count`, `webhook_retry_delay`, `webhook_secret`,
  `incoming_job_priority` (`1` high, `2` normal, `3` low).

A worker group with one member also shows its `resource`, `device`, `count` and `job_types` at the group level
(read-only).

#### POST /api/settings

Send only the fields to change. Returns `{"success": true}`, with `warning` (for example no workers configured),
`cpu_workers_retiring` (after `cpu_threads`) or `plex_webhooks_reregistered` (after a new webhook secret) when they
apply. A bad value returns `400` with `error` and saves nothing. The accepted keys are in
[Other processing settings](#other-processing-settings).

```json
{"thumbnail_interval": 10, "gpu_config": [{"device": "/dev/dri/renderD128", "ffmpeg_threads": 2}]}
```

- Allocate workers with the [worker-groups API](#worker-group-endpoints). `cpu_threads`, `gpu_threads` and the `enabled`
  and `workers` fields of `gpu_config` change the one matching group member, and are refused with `400` when several
  groups use that resource or the device's group has several members.
- With zero workers, jobs wait. Saving worker counts never clears Pause all or the Pause schedule.
- `selected_libraries` turns previews on for the listed libraries on the first Plex server and off for the rest. List
  each by id, or as an object with the `id`, `name` and `type` from `POST /api/plex/libraries`. A Photo library that
  isn't saved yet needs its `type`: by id alone it stays off.
- `markers` may be partial: `detect` merges key by key and `sources` by `id` (a list naming every source sets their
  order; a source named twice is a `400`). `api_key: "****"` keeps the stored TheIntroDB key and `""` clears it.

### Plex sign-in endpoints

| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/plex/auth/pin` | Create a sign-in PIN. Returns `id`, `code` and `auth_url`. |
| POST | `/api/plex/auth/pin/{id}` | Returns `{"authenticated": bool, "auth_token": "..." \| null}`. Nothing is saved. |
| GET | `/api/plex/servers` | The account's Plex servers, using the saved token or the `X-Plex-Token` header. `400` without a token. |
| POST | `/api/plex/libraries` | Body `{"url", "token", "verify_ssl"}`, all optional. Returns `{"libraries": [{"id", "name", "type"}]}`. |
| POST | `/api/plex/test` | Body `{"url", "token", "verify_ssl"}`. Returns `{"success", "server_name", "error"}`. |

Both `POST` routes default to the saved values, but send the saved token only to the saved URL. `400` when no URL or
token is available.

Each entry in `servers` has `name`, `machine_id`, `host`, `port`, `ssl`, `uri`, `owned`, `local` and `connections`
(`uri`, `address`, `port`, `protocol`, `ssl`, `local`, `relay`).

### Worker group endpoints

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/worker-groups` | `groups`, `revision`, `timezone`, `timezone_label`, `limits`, `hardware`, `nodes`, `capacity`, `warnings`, `processing_paused` and `pause_reasons`. |
| PUT | `/api/worker-groups` | Replace all groups with `{"groups": [...], "revision": N}`. `400` for an invalid configuration. `409` when the revision has moved on: reload and resubmit. |
| POST | `/api/worker-groups/{id}/scale` | Exactly `{"delta": 1}`, `{"delta": -1}` or `{"enabled": bool}`. `404` for an unknown group, `409` for `delta` on a group with several members (use the member route), `400` for a bad action or limit. |
| POST | `/api/worker-groups/{id}/members/{member_id}/scale` | Exactly `{"delta": 1}` or `{"delta": -1}`. `404` for an unknown group or member, `409` for a disabled group, `400` outside 1-64 workers or past a limit. |

```json
{
  "revision": 3,
  "groups": [{
    "id": "off-hours",
    "name": "Off-hours",
    "enabled": true,
    "availability": {
      "mode": "scheduled",
      "windows": [{"days": [0,1,2,3,4,5,6], "start": "01:00", "end": "07:00"}]
    },
    "members": [
      {"id": "gpu", "resource": "gpu", "device": "cuda:0", "count": 3, "job_types": ["previews", "intro_credits"]},
      {"id": "cpu", "resource": "cpu", "device": null, "count": 10, "job_types": ["loudness"]}
    ]
  }]
}
```

- A group sent with `resource`, `device`, `count` and `job_types` and no `members` is one member. With both, a
  group-level field that disagrees with the only member is a `400`.
- Scaling to zero disables the group and keeps its count; `enabled: true` restores it.
- A successful change returns the `GET` body plus `success: true`. A `warning` means the settings were saved but not
  applied to the running workers: check the logs.
- Each entry in `nodes` has `id`, `name`, `state`, `reason`, `cause`, `roles`, `devices` and `cpu_cores`.
- `capacity.groups` rows have `id`, `name`, `desired` (saved count), `target` (with current hours and hardware),
  `available` (zero during Pause all), `busy`, `finishing`, `state`, `next_available_at` and `members` (per device:
  `id`, `resource`, `device`, `node`, `node_name`, `reason`, the same counts and `state`).
- `state` is `active`, `disabled`, `off_hours`, `hardware_unavailable`, `node_unavailable` or `draining`.
- `capacity.current` and `peak` total this app's workers by CPU and GPU, now and at the weekly maximum.
  `nodes_current` and `nodes_peak` do the same for nodes.
- `warnings` have a `code`: `hardware_unavailable`, `node_unavailable` or `no_eligible_workers` (a job type that no
  group can run outside the Pause schedule).

### Nodes endpoints

A `NODE_ROW` has `id`, `name`, `url`, `connects`, `last_called`, `enabled`, `state`, `reason`, `version`, `roles`,
`legacy`, `platform`, `gpus`, `cpu`, `busy`, `last_seen`, `checking`, `path_mappings`, `used_by` (`{"groups",
"servers"}`), `to_fix` (`{"must_fix", "recommended"}`), `edit_tag`, `workers` and `running`. It never holds the key.
`enabled` is `false` for a paused node. `workers` has a `{"device", "count"}` for each GPU with workers and for the CPU,
whose `device` is `null`. `running` lists the files its workers hold, each `{"title", "kind", "percent", "device",
"on_cpu"}`; `on_cpu` is `true` while a GPU worker does its file on the CPU, because its GPU couldn't. `connects` is
`node` for one that calls the app, `address` for one the app calls. `last_called` is when a node last called, in seconds
since the epoch, or `null`. In `used_by`, a group's `only_node` is `true` when all its devices are on this node.

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/nodes` | Every `NODE_ROW`, plus `app_version` and `this_app` (this app's `gpus`, `cpu`, `workers` and `running`). |
| POST | `/api/nodes/probe` | `{"url", "key"}`, plus `id` to reuse a saved key with `****`. Reports what answers there; saves nothing. |
| POST | `/api/nodes` | Add a node (the [`nodes`](#nodes) fields). `201` with its row. `400` for a bad field, `409` if already added. |
| PUT | `/api/nodes/{id}` | Change `name`, `url`, `key`, `enabled` or `path_mappings`. Without `key`, or with `****`, the saved key stays. A node that calls the app takes no `url` or `key` (`400`). With `edit_tag`, `409` if the node changed since you read it. |
| DELETE | `/api/nodes/{id}` | Remove it and take it out of its worker groups. A group with no other device is removed too. `409` with `used_by` while a Plex server uses it. `warning` when the workers couldn't be refreshed. |
| POST | `/api/nodes/pairing` | Make a one-time code, for a new node or for `{"node_id"}`. `201` with `id`, `code`, `expires_at`, `version`, `released`, `commit`, `puid`, `pgid`. `commit` is empty when the app doesn't know its full commit. |
| GET | `/api/nodes/pairing/{id}` | What became of a code: `state` (`waiting`, `refused`, `connected` or `expired`), `kind`, `message`, `node_id`, `name`, `gpu`, `was_here`. |
| POST | `/api/nodes/check` | Check every enabled node in the background. `202`; rows show `checking` until done. |
| POST | `/api/nodes/{id}/check` | Check one node the same way. |
| POST | `/api/nodes/{id}/rescan-gpus` | Detect its GPUs again. Returns the row. `502` if it can't be asked. |
| POST | `/api/nodes/{id}/test-access` | Ask the node to find files from each enabled library, with its saved or posted `path_mappings`. Each library's `outcome` is `ok`, `failed`, `unreadable`, `unmapped`, `empty` or `skipped`. `502` if it can't be asked. |
| GET | `/api/nodes/{id}/suggested-mappings` | Suggested `path_mappings`, one per library folder. |
| GET | `/api/nodes/{id}/health` | Its Setup Health. |
| GET | `/api/nodes/{id}/log` | `{"lines": [{time, level, message}]}`, oldest first. `?lines=` 1-2000, default 200. `502` if it can't be read. |

An unknown `id` is `404`.

A worker node that calls the app uses these. `/api/node-link/pair` takes the code from **Add node** with no sign-in, and
returns the node's key. The others take that key, as `Authorization: Bearer <key>`, with `X-MPG-Link-Node: <node id>`.
The access token doesn't open them.

| Method | Endpoint | What the node does |
|---|---|---|
| POST | `/api/node-link/pair` | Trades a code for its own key. |
| POST | `/api/node-link/next` | Asks for work. The app holds the request for up to 10 seconds. |
| POST | `/api/node-link/answer/{message_id}` | Sends an answer back, in pieces. |
| POST | `/api/node-link/bye` | Says it is stopping. |
| POST | `/api/node-link/enabled` | `{"link", "enabled"}` pauses (`false`) or resumes its own node. Answers `{"enabled"}`. |

### Processing state (Pause all)

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/processing/state` | `{"paused": bool, "reasons": ["manual", "quiet_hours"]}`. Pause all survives restarts. |
| POST | `/api/processing/pause` | Turn Pause all on. Returns `{"paused": true}`. |
| POST | `/api/processing/resume` | Turn Pause all off. Returns `paused` and `reasons`: the Pause schedule can still hold processing. |

### Jobs endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/jobs` | List jobs (filtered, paged). |
| POST | `/api/jobs` | Create a library job. |
| GET | `/api/jobs/{id}` | Job details. |
| GET | `/api/jobs/{id}/attempts` | Attempts of a retrying job. |
| GET | `/api/jobs/{id}/file-list` | `{"files": [{"title", "name", "path"}], "total": N}`, the job's first files. `?limit=` default 10, max 50. |
| POST | `/api/jobs/{id}/cancel` | Cancel the job. A finished job is returned unchanged. |
| POST | `/api/jobs/{id}/pause` | Pause one pending or running job. `409` for a finished job. Doesn't change Pause all. |
| POST | `/api/jobs/{id}/resume` | Remove this job's pause. Returns the job plus `processing_paused`. `409` for a finished job, or one paused only by a schedule's stop time that will still resume it. |
| POST | `/api/jobs/{id}/priority` | Body `{"priority": "high"\|"normal"\|"low"}` or `1`\|`2`\|`3`. `400` for anything else. |
| POST | `/api/jobs/{id}/retry-now` | Skip the retry countdown. Returns `{"fired", "job_id", "retry_job_id"}`. `400` if the job isn't retrying, `409` if no retry is waiting. |
| DELETE | `/api/jobs/{id}` | Delete a job. `404` if unknown or running. |

An unknown id is `404`. Priority `1` is high, `2` normal, `3` low. Jobs wait by priority, then creation time.

#### GET /api/jobs

| Parameter | Meaning |
|---|---|
| `page` | Default `1`. `0` returns all jobs. |
| `per_page` | Default `50`, maximum `200`. |
| `status` | `active` (pending or running, including paused and retrying), `running`, `pending`, `completed`, `failed`, `cancelled`, `paused` (paused on its own), `chapter_warnings` (finished preview jobs with chapter problems) or `all`. Anything else is a `400`. |
| `q` | Case-insensitive search of job, library, source and server names. |
| `kind` | `previews`, `intro_credits`, `loudness` or `voice`. Anything else is a `400`. |
| `server_id` | Jobs started on, publishing to, or touching that server's libraries. |
| `library_server_id` and `library_id` | One server and library. Send both or neither. |
| `include_retry_attempts` | `1` lists each retry attempt separately. |

Running jobs come first, then pending by priority and age, then finished, newest first.

The response has `jobs`, `total`, `page`, `per_page`, `pages`, `filter_options` (`servers`, `libraries`) and
`chapter_warning_count`. Each job in the list also has `library_names` and `library_scope`.

A job object:

```json
{
  "id": "job-123",
  "kind": "previews",
  "status": "running",
  "priority": 2,
  "paused": false,
  "created_at": "2026-01-15T10:30:00+00:00",
  "started_at": "2026-01-15T10:30:05+00:00",
  "completed_at": null,
  "library_id": "1",
  "library_name": "Movies",
  "server_id": "plex-household",
  "server_name": "Household Plex",
  "server_type": "plex",
  "parent_schedule_id": "",
  "source_label": "",
  "waiting_server_types": [],
  "publishers": [],
  "progress": {
    "percent": 45.0,
    "current_item": "Movie Title",
    "total_items": 100,
    "processed_items": 45,
    "speed": "...",
    "current_file": "/media/movies/Movie Title.mkv",
    "current_files": [],
    "outcome": {"generated": 40, "skipped_bif_exists": 5},
    "retry_eta": null,
    "retry_wait_total": null,
    "marker_sources": null,
    "cpu_fallback_files": 0,
    "slow_path_files": 0,
    "slow_path_interval": 0
  },
  "error": null,
  "config": {}
}
```

`status` is `pending`, `running`, `completed`, `failed` or `cancelled`. Each `publishers` row has `server_id`,
`server_name`, `server_type`, `adapter_name`, `status`, `message` and `canonical_path`.

#### POST /api/jobs

```json
{"library_id": "1", "library_name": "Movies"}
```

Also accepted:

- `library_ids` and `library_names` (lists).
- `libraries`: `{"server_id", "library_id"}` pairs. Picks on several servers make one job, and a shared file is
  processed once.
- `server_id`: publish only there.
- `priority`: `high`, `normal`, `low` or `1`-`3`. Default normal.
- `config`: `force_generate`, `regenerate_thumbnails`, `sort_by`, `selected_libraries`, `selected_library_ids`,
  `redo_older` (`previews`, `chapter_thumbnails`: redo only what an earlier version of this app made) and the
  [media filters](#per-job-media-filters). Other keys are dropped.

`201` with the job. `400` for an invalid filter, priority or library name. `503` when the config folder isn't writable.

```json
{
  "library_id": "1",
  "config": {"sort_by": "newest", "added_filter": "last_days", "added_last_days": 30, "movie_year_from": 2020}
}
```

For TV libraries, `"latest_seasons": 2` takes the two newest seasons of each show. In mixed selections, year filters
apply to movies, season filters to episodes and added-date filters to both.

#### GET /api/jobs/{id}/attempts

Returns `{"chain_id", "attempts": [...], "max_attempts"}`. The first attempt is the original job
(`retry_attempt: 0`, `is_originating: true`), then each retry in order. `404` when the job has no retries.

### Schedules endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/schedules` | `{"schedules": [...], "load_status": {...}}`. |
| GET | `/api/schedules/{id}` | One schedule. |
| POST | `/api/schedules` | Create a schedule (`201`). |
| PUT | `/api/schedules/{id}` | Update a schedule. |
| DELETE | `/api/schedules/{id}` | Delete a schedule. |
| POST | `/api/schedules/{id}/run` | Run now. Returns `{"success": true, "paused": bool}`; `paused` means the job waits for processing to resume. |
| POST | `/api/schedules/{id}/enable` and `/api/schedules/{id}/disable` | Returns the schedule. |
| GET | `/api/schedules/builtin` | `{"jobs": [...]}`: `library_health` (`enabled`, `time`, `catch_up`, `catch_up_max_files` 500, `next_run`) and `check_servers` (`enabled`, `time`, `intro_credits_on`, `next_run`). |
| PUT | `/api/schedules/builtin/{id}` | Change `time` (`HH:MM`), `enabled` or, for `library_health`, `catch_up`. `400` for a bad value or field. |
| POST | `/api/schedules/builtin/{id}/run` | Run now. `{"ok": true}`; `check_servers` adds `job_id` and `reused`. `409` when a check is already running, or Intro & Credits is off on every server. |
| POST | `/api/schedules/recover_from_backup` | Restore `schedules.json` from its newest backup. `{"status": "ok"}`, or `409` with `status` (`no_backup`, `write_failed`) and `error`. |

An unknown id is `404`. A change gets `503` when the config folder isn't writable.

#### POST /api/schedules

| Field | Meaning |
|---|---|
| `name` | Required. |
| `cron_expression` or `interval_minutes` | One is required. |
| `library_id` or `library_ids`, `library_name` | The libraries. |
| `server_id` | Pin to one server. `""` on a `PUT` clears it. |
| `enabled` | Default `true`. |
| `priority` | `1`, `2` or `3`. Omitted on `POST`: a Recently added scan follows `incoming_job_priority`, a full library runs at Normal. Omitted on `PUT`: unchanged. `null` on `PUT`: cleared. |
| `stop_time` | `HH:MM`, container time. Cron schedules only. |
| `config` | Below. Other keys are dropped. |

`400` for an invalid value.

```json
{"name": "Nightly Movies", "library_id": "1", "cron_expression": "0 2 * * *"}
```

```json
{
  "name": "Recently Added Scanner",
  "library_id": null,
  "interval_minutes": 15,
  "config": {"job_type": "recently_added", "lookback_hours": 1}
}
```

`config.job_kinds` is a non-empty list of `previews`, `intro_credits`, `loudness` and `voice`. Omitted, a Recently added
schedule runs all four and any other runs `["previews"]`.

`config.job_type`:

- `full_library` (default): one job per kind over the schedule's libraries. Previews does the items missing previews.
  Accepts the [media filters](#per-job-media-filters). With no `priority`, Previews runs at its usual priority and the
  other kinds at Low. `config.libraries` (`[{"server_id", "library_id"}]`) picks exact libraries, over several servers
  if needed. A kind is skipped while its earlier job from this schedule is pending or running.
- `recently_added`: one Recently added scan of items added in the last `config.lookback_hours` (1-720).
  `library_id: null` scans the libraries selected in Settings, or all supported ones. Previews run only if listed; the
  other kinds run as follow-up jobs for the files found.

`config` also takes `sort_by`, `force_generate`, `redo_older`, `server_id`, `selected_libraries` and
`selected_library_ids`.

At `stop_time` the schedule's jobs and their retries pause. The next start, or **Run now**, resumes them and creates no
new jobs that time. You can't resume them by hand before then. If you delete, turn off or change the schedule so it
won't resume them, they stay paused until you resume them.

Timed starts during Pause all or the Pause schedule are skipped, with no catch-up.

### System endpoints

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| GET | `/api/health` | No | Health check. |
| GET | `/api/system/status` | Yes | `gpus`, `gpu_check_unfinished`, `gpu_check_error`, `running_job`, `pending_jobs`. |
| GET | `/api/system/config` | Yes | Current configuration. |
| POST | `/api/system/star-card/answered` | Yes | Hides the Dashboard's GitHub star card for good. Sets `star_card_answered` to `true` in `settings.json`. |
| GET | `/api/libraries` | Yes | Enabled libraries of every enabled server, or of `?server_id=`. Each has `id`, `name`, `type` (`movie`, `show`, `photo` or empty), `agent`, `display_type`, `scan_note` (why a scan finds nothing), `server_id`, `server_name`, `server_type`. A server that can't be listed is in `errors`; with `?server_id=` it is a `502`. `url` or `token` in the query is a `400`. |

### Multi-media-server endpoints

Per-server details are in [Multi-server](multi-server.md). An unknown server is `404`. Routes that contact a saved
server answer `409` when it is disabled.

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/servers` | `{"servers": [...]}`, secrets redacted. |
| POST | `/api/servers` | Add a server (`type`, `name`, `url`; optional `id`, `auth`, `libraries`, `path_mappings`, `output`). `201`; `409` if the `id` exists. |
| GET | `/api/servers/{id}` | One server. `library_notes` says why a library can't be scanned. |
| PUT, PATCH | `/api/servers/{id}` | Partial update. Redacted secrets are kept; a new scheme, host or port needs them again. A partial `markers` merges (a key sent as `null` wins), and `"markers": null` resets it with Intro & Credits off. |
| DELETE | `/api/servers/{id}` | Remove it. Returns `{"deleted": id}`. |
| POST | `/api/servers/test-connection` | Test an unsaved server. `200` with `ok`, `server_id`, `server_name`, `version`, `message`, and `error` on failure. `400` for a bad body. |
| POST | `/api/servers/{id}/refresh-libraries` | Fetch the libraries again. Returns `libraries`, `count`, `new_libraries_off`. `502` when the server can't list them. |
| POST | `/api/servers/auth/emby/password` | `{"url", "username", "password"}` for an Emby token. |
| POST | `/api/servers/auth/jellyfin/password` | The same for Jellyfin. |
| POST | `/api/servers/auth/jellyfin/quick-connect/initiate` | `{"url"}`. Returns `code` and `secret`. |
| POST | `/api/servers/auth/jellyfin/quick-connect/poll` | `{"url", "secret"}`. Returns `authenticated`. |
| POST | `/api/servers/auth/jellyfin/quick-connect/exchange` | `{"url", "secret"}` for a token. |
| GET | `/api/servers/{id}/health-check` | Settings audit: `vendor`, `issues` (`flag`, `label`, `severity`, `current`, `recommended`, `rationale`, `library_id`, `library_name`, `fixable`), `issue_count`, `fixable_count`. `502` if settings can't be read. |
| POST | `/api/servers/{id}/health-check/apply` | `{}` fixes everything; `{"flags": [...]}` fixes some; `{"set": [{"flag", "value": bool, "library_ids"}]}` sets values. A change that deletes previews also needs `confirm: {flag: phrase}`. Returns `ok`, `results` (keyed `<library_id>:<flag>`), `error`. `400` for a bad body, `502` if it fails. |
| GET | `/api/servers/{id}/previews-readiness` | The [Setup Health](guides/previews-readiness.md) checks (below). |
| POST | `/api/servers/{id}/install-plugin` | Install Media Preview Bridge on Jellyfin or Emby and restart it. Returns `ok`, `steps` (`step`, `ok`, `detail`), `error`, and for Emby `manual` (`true`: install the DLL by hand). |
| POST | `/api/servers/{id}/uninstall-plugin` | Jellyfin only. Remove the plugin and restart. |
| POST | `/api/servers/{id}/plex-library-markers` | Plex only. Turn on a library's intro/credits marker settings. Body `{"library_id", "prefs": [...]}` (`enableIntroMarkerGeneration`, `enableCreditsMarkerGeneration`). |
| POST | `/api/servers/{id}/plex-marker-detection` | Plex only. Set server-wide detection to Never. Body `{"types": ["intro", "credits"]}`. |
| POST | `/api/servers/{id}/plex-scheduled-jobs` | Plex only. Let new previews show without waiting for Plex's maintenance window. `409` when no job waits on one. |
| POST | `/api/servers/{id}/plex-loudness-analysis` | Plex only. Set Plex's loudness analysis to Never in every library, including music. Existing measurements are kept. |
| POST | `/api/servers/{id}/plex-voice-activity` | Plex only. Set **Generate voice activity data** to Never. |
| POST | `/api/servers/{id}/plex-voice-library-activity` | Plex only. Turn voice activity off in this app's libraries. Body `{"library_ids": [...]}`. |
| POST | `/api/servers/{id}/plex-loudness-library-analysis` | Plex only. Turn Plex's loudness analysis off in this app's libraries. Body `{"library_ids": [...]}`. |
| POST | `/api/servers/{id}/previews-readiness/dismiss` and `/undismiss` | Hide or show a recommended check. Body `{"check_id"}`. |
| GET | `/api/bif/trickplay/frame?server_id=...&sheets_dir=...&index=N&tile_width=10&tile_height=10` | One thumbnail JPEG from a trickplay tile sheet. |

The loudness and voice activity routes need the feature on (`400` if not), selected libraries, CPU worker hours outside
the Pause schedule, and a passing check that this app can write to Plex (`409` for each). A `library_ids` entry outside
this app's libraries is a `400`. Check `ok` even on `200`: Plex can refuse the change. The marker and fix routes return
`ok` and `error`, and `400` for bad input or a non-Plex server.

Signing in from a script: the password routes and `exchange` return `ok`, `access_token`, `user_id`, `server_id`,
`server_name` and `message`; a refused sign-in is `200` with `ok: false`. They also take `verify_ssl`. Put the token in
the `auth` block of `POST /api/servers` with `method` `password` or `quick_connect`, or skip signing in with
`{"method": "api_key", "api_key": "..."}`. Quick Connect must be turned on in Jellyfin.

`previews-readiness` returns
`{vendor, overall_ok, sections: [{id, title, ok, severity, checks: [{id, label, tooltip, ok, severity, current, recommended, actions: {enable?, disable?}, reason, meta}]}]}`.
A check may also have `informational`, `dismissed`, `optional_action` (a name in `actions`) and `optional_label`. A
check that fails to run answers `502`.

### Inspector endpoints

The [Inspector](guides.md#inspector) page (`/inspector`) also uses `GET /api/media/search`, `GET /api/markers/item`,
`GET /api/bif/frame` and `GET /api/bif/trickplay/frame`.

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/inspector/status` | Preview and Intro & Credits state for search rows. |
| POST | `/api/inspector/show` | A show's seasons and episodes. |
| GET | `/api/inspector/file?path=...` | One file's previews, loudness, voice activity, job and versions. |
| GET | `/api/inspector/frames?path=...&start_ms=...&count=...&width=...` | Frames one second apart, read from the video. |
| POST | `/api/inspector/delete-preview` | Delete the previews this app made for a file, on every server. Body `{"path"}`. Returns `results` (`server_id`, `server_name`, `server_type`, `status`, `message`); `status` is `deleted`, `none`, `left` (not provably this app's) or `failed`. `400` outside a library, `409` while a job has the file. |

#### POST /api/inspector/status

Body `{"paths": [...]}`: at most 30 local file paths. Returns `{"items": {"<path>": {...}}}`. A path outside every
library is `{"in_library": false}`; others look like this:

```json
{
  "in_library": true,
  "exists": true,
  "kind": "movie",
  "quality": "2160p Dolby Vision",
  "servers": ["Plex"],
  "preview": {"state": "ready", "frames": 4089, "servers": ["Plex"]},
  "markers": {"state": "not_checked", "label": "Not checked yet"}
}
```

`quality` comes from the file name. `preview.state` is `ready`, `missing` or `unknown` (a server couldn't be asked).
`frames` is `null` for trickplay.

| `markers.state` | `label` |
|---|---|
| `not_checked` | Not checked yet |
| `both` | Intro + credits |
| `credits` | Credits set (film), Credits only (episode) |
| `intro` | Intro only |
| `none` | Nothing found |

A file that couldn't be checked (12-second limit) has `error`. `400` for a bad body or more than 30 paths.

#### POST /api/inspector/show

Body `{"paths": [...]}`: a show's folders, at most 10. Returns
`{"seasons": [{"season": 1, "label": "Season 1", "episodes": [{"path", "code": "E01", "episode": 1, "markers": {"state", "label"}}]}]}`,
Specials last. `400` when no path is a folder in a library.

#### GET /api/inspector/file

Returns `canonical_path`, `exists` (`false`: gone from disk; `null`: not in a library and unknown to this app),
`in_library`, `known`, `title`, `kind` and `quality`. A file that exists in a library also has:

| Field | Meaning |
|---|---|
| `duration_ms` | Stored duration, else thumbnails × interval. |
| `previews` | One row per server holding the file (below). |
| `preview` | The row the thumbnails are drawn from, with a corrected `interval_ms`. |
| `versions` | `[{path, label, current}]` when a server keeps several versions. |
| `job` | The pending or running job (`id`, `kind`, `status`, `name`, `percent`), or `null`. |
| `loudness` | Plex loudness measurements per server (below), even with loudness off here. |
| `voice` | One row per Plex server with the file (below). |

A `previews` row has `server_id`, `server_name`, `server_type`, `kind` (`bif` or `trickplay`), `path`, `exists`,
`note`, `error`, `versions` and, if it exists, `frame_count`, `interval_ms`, `file_size`, `created_at` (trickplay adds
`tile_width`, `tile_height`, `sheets_dir`). Each server is given 8 seconds.

A `loudness` row has `server_id`, `server_name`, `server_type`, `enabled` (the library switch), `source`,
`source_note`, `state` (`available`, `not_analysed`, `partial`, `unavailable`, `unsupported`), `note` and `streams`.
A stream has `item_id`, `part_id`, `part_file`, `stream_id`, `index`, `codec`, `language`, `channels`, `title`,
`default`, `state`, `note`, `analysis_version`, `normalization_available`, `integrated_lufs`, `true_peak_dbtp`,
`lra_lu`, `threshold_lufs` and `gain_offset_db`. Measurements are numbers, `null`, or `"-inf"`/`"inf"` for silence and
very short tracks. `available` doesn't prove Plex has measured a replacement file of the same size and path.

A `voice` row has `server_id`, `server_name`, `server_type`, `enabled`, `state` (`ok`, `unavailable`), `note`,
`database_note` and `parts`. A part has `item_id`, `part_id`, `part_file`, `has_voice_activity`, `subtitles`
(external: `stream_id`, `language`, `can_auto_sync`) and `database` (`null` if unreadable): `mark`, `mark_done`,
`blob_present`, `track` (`index`, `language`, `why`) and `written_by_app` (`{version}` or `null`).

`400` when `path` isn't an absolute path in the media folder.

#### GET /api/inspector/frames

Query: `path` (required), `start_ms` (default 0), `count` (1-14, default 7), `width` (160, 240, 320 or 480; default
320). Returns `{"path", "start_ms", "step_ms": 1000, "frames": [{"t_ms", "src"}]}`, `src` being a JPEG data URI.

The file must be a video in a server library that this app or a server knows. Nothing is written next to the media. At
most two reads run at once, each up to 30 seconds. HDR10 and HLG use your tone-mapping setting. `400` for a bad query
or path, `404` for an unknown file, `502` when a server can't be asked or ffmpeg can't read it, `503` when busy (retry).

### Webhook endpoints

Each call needs the `webhook_secret` or the access token, as `X-Auth-Token`, `Authorization: Bearer`, the HTTP Basic
password or `?token=`. No CSRF token.

`POST /api/webhooks/incoming` works for every sender. Use `POST /api/webhooks/server/{server_id}` when two servers
share a path. See [Webhook configuration](multi-server.md#webhook-configuration-per-vendor) for each server type.

`/radarr`, `/sonarr`, `/sportarr` and `/custom` accept `?server_id=` to publish to one server. `/incoming` and
`/server/{server_id}` accept `regenerate` (body field or query, `true`) to remake an existing preview.

#### Webhook delay parameter

`POST /api/webhooks/radarr`, `/sonarr`, `/sportarr`, `/custom`, `/plex`, `/incoming` and `/server/{server_id}` accept
`?delay=<seconds>`, a whole number from 1 to 3600 (otherwise `400`). The default is the `webhook_delay` setting.

| Routes | How the wait works |
|---|---|
| `/radarr`, `/sonarr`, `/sportarr`, `/custom`, `/plex` | Files are batched. Each new file restarts the wait with its delay, up to the larger of 600 seconds and the longest delay, from the first file. Later files start a new batch. |
| `/incoming`, `/server/{server_id}` | Each file gets its own job and wait. |

Waits survive a restart while **Restart recovery** is on. **Start now** skips one.

#### POST /api/webhooks/incoming

Reads Plex, Emby, Jellyfin, Sonarr, Radarr or `{"path": "..."}` bodies and sends each file to every server that owns
it (an Emby or Jellyfin event: only the sender).

`202` with `status: "queued"`, `kind`, `canonical_path`, `job_id` and `message`. Several files return `jobs` plus
`version_count` or `file_count`. `status` is `ignored_duplicate` for a repeat and `ignored` for anything not acted on
(with webhooks turned off too). `400` for an unrecognised payload, `413` above 1 MiB.

#### POST /api/webhooks/server/{server_id}

Like `/incoming`, for one server only. `404` for an unknown server; a disabled one answers `202` `ignored`.

#### POST /api/webhooks/radarr

```json
{"eventType": "Download", "movie": {"title": "Inception", "folderPath": "/movies/Inception (2010)"}}
```

`202` `{"success": true, "message": "Job created for 'Inception'"}`. `200` when nothing is queued. `400` for a body
that isn't JSON. `{"eventType": "Test"}` returns `200`.

#### POST /api/webhooks/sonarr

Same responses as Radarr.

```json
{"eventType": "Download", "series": {"title": "Breaking Bad"}, "episodeFile": {"relativePath": "Season 01/S01E01.mkv"}}
```

#### POST /api/webhooks/custom

```json
{"file_paths": ["/media/tv/Show/Season 01/S01E01.mkv"], "title": "Optional label"}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `file_path` | string | One of the two | One absolute file path. |
| `file_paths` | array | One of the two | Several absolute file paths. |
| `title` | string | No | Label for history and jobs. |
| `eventType` | string | No | `"Test"` checks the connection (`200`). |

`202` `{"success": true, "message": "Job created for 1 file"}`. `400`
`{"success": false, "error": "Payload must include 'file_path' (string) or 'file_paths' (array of strings)"}`.

#### POST /api/webhooks/plex

Plex's own webhook (needs Plex Pass): `multipart/form-data` with a JSON `payload` part. Only `library.new` queues work,
for the server that sent it when that can be told (use `/incoming` for every server). Other events return `200`.
`400` for an unreadable payload or a missing `Metadata.ratingKey`. File paths come from `Metadata.Media[].Part[].file`,
else from Plex by `ratingKey`. Registering creates a webhook secret if there is none, and puts it in the URL.

> [!IMPORTANT]
> Plex sends no library events while push notifications are off. Turn on **Enable mobile push notifications** in Plex
> Web → Settings → General. See [Auto-trigger from Plex](guides.md#auto-trigger-from-plex-no-sonarrradarr).

#### POST /api/settings/plex_webhook/register

The three `plex_webhook` routes need the token or a session, even before setup is finished.

```json
{"server_id": "plex-household", "public_url": "http://your-host:8080"}
```

Both are optional: the first Plex server, and the saved public URL or this request's address. Only the scheme and host
of `public_url` are used. It registers `/api/webhooks/server/{server_id}` with that server's plex.tv account and
replaces this server's earlier entries. An `/api/webhooks/incoming` entry on the same host keeps its address and gets
the webhook secret.

`200` with `success`, `server_id`, `registered_in_plex` and `public_url`. Errors: `400` (`reason` `missing_token`,
`missing_url`), `403` (`plex_pass_required`), `404` (`server_not_found`), `502` (plex.tv failed).

#### POST /api/settings/plex_webhook/unregister

Optional `server_id`. Removes this server's webhook from plex.tv and returns `registered_in_plex: false`. An
`/api/webhooks/incoming` entry you added by hand at another address stays. `502` if plex.tv fails.

#### GET /api/settings/plex_webhook/status

Optional `?server_id=`. Returns `server_id`, `server_name`, `registered_in_plex`, `public_url`, `default_url`,
`has_plex_pass`, `error`, `error_reason` and `warning`.

#### GET /api/settings/emby_webhook/info and GET /api/settings/jellyfin_webhook/info

What to enter in Emby's or Jellyfin's webhook setup. Needs `?server_id=`: `400` without it or for another server type,
`404` for an unknown server. Returns `webhook_url`, `auth_header_name`, `webhook_secret_set`, `plugin` (instructions)
and `contact` (the last request received), never the secret.

To run a Recently added scan now, call `POST /api/schedules/{id}/run` on its schedule.

#### GET /api/webhooks/history

`{"events": [...]}`, newest first, at most 100. An event has `timestamp`, `source`, `event_type`, `title`, `status`
and, where known, `server_id` (`"all"` for every server), `server_name`, `server_type`, `job_id`, `path_count` and
`files_preview` (up to 20 file names).

#### DELETE /api/webhooks/history

Clears the history. Returns `{"success": true}`.

### Error responses

Errors are `{"error": "..."}`, sometimes with `message`, `reason`, `hint`, `ok: false` or `success: false`. A failed
connection test or server sign-in answers `200` with `ok: false`.

| HTTP status | Meaning |
|-------------|---------|
| `400` | Invalid request, or a missing or stale CSRF token. |
| `401` | Missing or invalid token. |
| `403` | Not allowed, for example a folder that can't be browsed. |
| `404` | Unknown job, schedule, server or other resource. |
| `409` | Conflicts with the current state, for example a stale `revision`. |
| `413` | Request body above 1 MiB (the full-backup upload allows 2 GiB). |
| `429` | [Rate limit](#rate-limiting). |
| `500` | Internal error: see this app's log. |
| `502`, `504` | A media server, node or plex.tv failed or timed out. |
| `503` | The config folder isn't writable, or a resource is busy. |

---

## WebSocket events

The Dashboard gets live updates over Socket.IO on the `/jobs` namespace. It uses HTTP long-polling only, and needs a
signed-in browser session (or proxy sign-in).

```javascript
const socket = io('/jobs', {transports: ['polling']});
```

| Event | Payload |
|-------|---------|
| `job_created`, `job_started`, `job_updated`, `job_completed`, `job_failed`, `job_cancelled` | The job object. |
| `job_progress` | `{job_id, kind, progress, publishers}` |
| `job_paused`, `job_resumed` | `{job_id, paused}` |
| `job_deleted` | `{job_id}` |
| `jobs_cleared` | `{count}` |
| `worker_update` | `{workers: [...]}` |
| `processing_paused_changed` | `{paused}` |

```json
{
  "job_id": "job-123",
  "kind": "loudness",
  "progress": {"percent": 50.0, "processed_items": 50, "total_items": 100, "current_files": ["/media/movies/Film.mkv"]},
  "publishers": []
}
```

In loudness and voice activity jobs, `progress.current_files` lists the local paths being worked on now, one per busy
worker (a path can appear twice).

The `/logs` namespace sends `log_message` events. Send `set_level` with `{"level": "INFO"}` (`DEBUG` to `CRITICAL`) to
change the minimum level; it starts at `log_level`.

---

## Other endpoints

These need the access token unless marked "No token needed".

### Auth & token management

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/auth/status` | `authenticated` and `auth_method`. No token needed. |
| POST | `/api/auth/login` | Sign a browser in with `{"token": "..."}` and the CSRF token. `{"success": true}`, or `401` `Invalid access token`. No token needed. |
| POST | `/api/auth/logout` | End this session. No token needed. |
| POST | `/logout` | The nav's **Sign out** (needs the CSRF token). `GET /logout` only asks "Sign out?". |
| POST | `/api/token/regenerate` | New random token, returned once in `token`. Signs every browser out. `409` when `WEB_AUTH_TOKEN` is set, `500` if it can't be saved. |
| POST | `/api/token/set` | Body `{"token", "confirm_token"}`, at least 8 characters. Returns the masked token and signs every browser out. `400` for a bad value, `409` when `WEB_AUTH_TOKEN` is set. |

### Jobs (beyond [Jobs endpoints](#jobs-endpoints))

| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/jobs/manual` | **Process a file or folder.** Body `{"file_paths": [...], "force_regenerate", "priority", "server_id", "redo_older"}`; only `file_paths` is required. `redo_older` is a list of `previews` and `chapter_thumbnails`: it redoes only what an earlier version of this app made. Paths must be inside `MEDIA_ROOT`; folders expand to their videos. `201` with the job, `400` for a bad path. |
| GET | `/api/media/search` | `?q=` (2 characters or more), optional `?server_id=`. Returns `results`: `kind` (`show`, `movie`, `episode`, `clip`), `title`, `year`, `paths`, `child_count`, `servers`. At most 25. |
| POST | `/api/jobs/{id}/reprocess` | Run a finished job again (`201`). Turns Pause all off; the Pause schedule still applies. A Check servers job answers `202` `{"job_id", "already_queued"}`. `409` while pending or running. |
| POST | `/api/jobs/{id}/fire-webhook-now` | Skip a webhook job's wait. `202`, or `404` when none is waiting. |
| POST | `/api/jobs/chapter-warnings/dismiss` | Hide the chapter-problem banner for current jobs. Returns `{"dismissed": n}`. |
| GET | `/api/jobs/{id}/logs` | `?offset=&limit=` (max 5000) or `?last=N`. |
| GET | `/api/jobs/{id}/files` | Per-file outcomes. `?page=&per_page=` (max 500), `?outcome=`, `?search=`. `?view=requested` lists the selected paths instead. Holds 5000 rows per outcome: past that, `list_truncated` and `truncated_outcomes` are set, and `processed_total` still counts all. |
| POST | `/api/jobs/cancel-bulk` | `{"job_ids": [...]}`, 1 to 500. Returns `cancelled` and `skipped` (`id`, `reason`: `not_found`, `not_active (<status>)`). |
| POST | `/api/jobs/clear` | Delete finished jobs: `{"statuses": [...]}` (default all finished) or `{"job_ids": [...]}`, not both. Returns `cleared`; with `job_ids` also `removed` and `skipped` (`not_found`, `not_finished (<status>)`, `retry_in_progress`). |
| GET | `/api/jobs/stats` | `total`, `pending`, `running`, `completed`, `failed`, `cancelled`. |
| GET | `/api/jobs/workers` | `workers`: type, state, current item, `group_id`, `group_name`, `group_resource`, `device`, `retiring`, `job_id`, `current_file`, `job_kind`, `paused`, `node` (`{"id", "name"}` or `null`), `node_state`, `node_cause`. |
| POST | `/api/workers/add` and `/api/workers/remove` | `{"worker_type": "CPU"\|"GPU", "count": N, "group_id", "member_id"}`. Changes a saved group. `409` when more than one group member matches. Busy workers finish their file first. |
| POST | `/api/jobs/{id}/workers/add` and `/api/jobs/{id}/workers/remove` | The same, only while that job runs (`400` otherwise). |

### Library Health

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/library-health` | `servers` (cached results; every cell has `older`, and `intro` and `credits` cells `redo_running`), `servers_configured`, `running`, `last_error`, `next_nightly_at`, `nightly_enabled`, `path_job_limit`. |
| POST | `/api/library-health/check` | Check every server. `202` `{"started", "progress"}`; `started` is `false` if one is running. |
| POST | `/api/library-health/cancel` | Stop the check. `{"cancelled": bool}`. |
| GET | `/api/library-health/files` | A library's to-do files. `server_id`, `library_id` and `feature` (`previews`, `chapters`, `loudness`, `voice`, `intro`, `credits`) are required; optional `q` (200 characters), `offset`, `limit` (default 100, max 500), `not_showing` (`1`, `0`). Returns `total`, `files` (`path`, `title`). `400` for a bad value. |
| POST | `/api/library-health/plex-reread` | Have Plex re-read items whose previews aren't showing. `{"server_id"}`. `202`. |
| POST | `/api/library-health/chapters-job` | Make a library's missing chapter thumbnails. `{"server_id", "library_id"}`. `202` `{"started", "files"}`. `400` when nothing is left or the feature is off, `404` for an unknown server. |

### Older results

See [After an upgrade, will files be redone?](faq.md#after-an-upgrade-will-files-be-redone). `{feature}` is `previews`,
`chapter_thumbnails`, `intro_credits`, `loudness` or `voice`.

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/results-versions` | `features`: `key`, `label`, `count`, `since`, `line`, `offer`, `show`, `enabled`. |
| POST | `/api/results-versions/{feature}/redo` | Redo only the older results. For `intro_credits`, only those the installed version can change, and an optional `{"server_id", "library_id"}` redoes one library. `202` `{"job_ids"}`. `400` when the feature is off everywhere or the library can't be redone, `404` for an unknown feature. |
| POST | `/api/results-versions/{feature}/keep` | Keep them. `{"ok": true}`, `404` for an unknown feature. |

### Pause schedule

| Method | Endpoint | Description |
|---|---|---|
| GET, POST | `/api/quiet-hours` | **Settings → Pause schedule**. Body `{"enabled": bool, "windows": [{"start": "HH:MM", "end": "HH:MM", "days": ["mon", ...]}]}`. `days` (`mon`-`sun`, default all) are the days a window starts. The response adds `day_basis: "start"` and `currently_in_quiet_window`. `400` for a bad window. |

### Settings & setup

| Method | Endpoint | Description |
|---|---|---|
| PUT | `/api/settings/log-level` | `{"log_level": "DEBUG"\|"INFO"\|"WARNING"\|"ERROR"\|"CRITICAL"}`. |
| POST | `/api/settings/validate-local-path` | `{"path"}`. Returns `exists`, `readable`, `error`. |
| POST | `/api/settings/validate-plex-config-folder` | `{"path"}`. Looks for `Media/localhost`. Returns `exists`, `valid_plex_structure`, `shard_count`, `writable`, `detail`, `error`. |
| POST | `/api/settings/validate-jellyfin-config-folder` | `{"path"}`. Returns `exists`, `valid_jellyfin_structure`, `writable`, `detail`, `error`. |
| GET | `/api/settings/backups` | `files`: the backups of `settings.json`, `schedules.json`, `webhook_history.json`, `setup_state.json`. `markers_restore_pending`: a database restore waits for a restart. |
| POST | `/api/settings/backups/restore` | `{"file", "backup"}`; without `backup`, the newest. The current file is backed up first. `404` for no such backup, `409` for one that is unreadable or from a newer version (nothing changes). |
| POST | `/api/settings/full-backup/download` | Zip of `settings.json`, `schedules.json`, `webhook_history.json`, `auth.json` and the Intro & Credits database. Browser session only. |
| POST | `/api/settings/full-backup/restore` | Multipart field `backup`, up to 2 GiB. Browser session only. A zip that fails a check changes nothing. Current files are backed up first; the database is restored at the next start. Returns `success`, `restored`, `markers_restore_pending`, `token_from_env`, `warning`. |

### Servers (beyond [Multi-media-server endpoints](#multi-media-server-endpoints))

| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/servers/{id}/test-connection` | Test a saved server. Optional `{url, verify_ssl, auth}` is tested, not saved. A new scheme, host or port needs `auth`. |
| PATCH | `/api/servers/{id}/enabled` | `{"enabled": bool}`. |
| POST | `/api/servers/{id}/vendor-extraction` | Turn the server's own preview generation during scans on or off. `{"scan_extraction": bool}`, optional `library_ids`. Returns `ok`, `results`, `ok_count`, `error_count`, `total`, `error`. |
| POST | `/api/servers/{id}/scheduled-trickplay` | Jellyfin only. `{"enabled": bool}` for its scheduled trickplay task. |
| POST | `/api/servers/{id}/trickplay-options` | Jellyfin only. Match the server-wide tile size and interval to what this app writes, and add its width. Returns `ok`, `error`, `before`, `after`. |

### Preview files (BIF viewer)

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/bif/info?path=` | `path`, `version`, `frame_count`, `frame_interval_ms`, `file_size`, `created_at`, `avg_frame_size`, `min_frame_size`, `max_frame_size`, `suspect_frame_count`, `suspect_frame_indices`. |
| GET | `/api/bif/frame?path=&index=` | One JPEG (`index` from 0). |

`path` must be a `.bif` in the Plex config folder or a server's library folders (otherwise `400`).

### Webhooks (beyond [Webhook endpoints](#webhook-endpoints))

| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/webhooks/sportarr` | For [Sportarr](https://github.com/Sportarr/Sportarr): Sonarr's format, or a flat `filePath`. |
| GET | `/api/webhooks/pending` | `pending`: `key`, `source`, `file_count`, `first_title`, `fire_at`, `remaining_seconds`. |

### System & diagnostics

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/system/timezone` | `timezone`, `tz_env_set`, and `warning` when it looks unset. |
| GET | `/api/system/media-servers` | `servers` (`id`, `name`, `type`, `enabled`, `url`, `status`, `error`, `server_id`), `cached`, `ttl`. `status`: `connected`, `unreachable`, `unauthorised`, `disabled`, `misconfigured`. |
| GET | `/api/system/vulkan` | `device`, plus `warning` (HTML) when Dolby Vision Profile 5 previews will have wrong colors. |
| GET | `/api/system/vulkan/debug` | Plain-text report to attach to GitHub issues. |
| GET | `/api/system/config-health` | `config`: whether the config folder is writable, and advisories. |
| POST | `/api/system/config-health/dismiss` | Hide one advisory for good. `{"kind"}`. |
| POST | `/api/system/rescan-gpus` | Detect GPUs again. `gpus`, `gpu_check_unfinished`, `gpu_check_error`. |
| GET | `/api/system/version` | `current_version`, `latest_version` (may be `null`), `update_available`, `install_type`, `label`, `state` (`update`, `current`, `unreleased`, `unknown`). |
| GET | `/api/system/browse` | Sub-folders of `?path=` (default `/`). `?include_files=1` adds videos, `?show_hidden=1` dot entries. System folders are refused (`403`). |
| GET | `/api/system/notifications` | `notifications`. |
| POST | `/api/system/notifications/{id}/dismiss` | Until the next restart. `media_mount_unhealthy` also comes back when a folder has a new problem. `400` for an unknown id. |
| POST | `/api/system/notifications/{id}/dismiss-permanent` | For good. `400` for an unknown id or a card that only dismisses until restart: `media_mount_unhealthy`, `library_health_check_failed`, `results_versions`, `gpu_keeps_failing_<device>`, `credits_on_cpu_<device>`, `node:<id>:<kind>`. |
| POST | `/api/system/notifications/reset-dismissed` | Bring dismissed ones back. |
| GET | `/api/system/whats-new` | `{has_new, entries}`: release notes since you last looked. |
| POST | `/api/system/whats-new/dismiss` | Mark them seen. |
| GET | `/api/logs/history` | `?limit=` (default 500, max 2000), `?level=` (minimum), `?before=` (ISO 8601). Returns `lines`, `has_more`, `oldest_ts`. |

---

## Rate limiting

Wrong access tokens and webhook secrets are limited per client address: 10 a minute in token headers, 10 on webhooks,
5 on the sign-in page and 10 on `POST /api/auth/login`; and 60 a minute per network connection (such as a reverse
proxy). Over a limit, even the right one gets `429` until the minute is up, except a webhook with the right webhook
secret and a worker node with its own key. Right ones never count. Wrong codes and keys from worker nodes are limited too.

These endpoints are limited on every call, per client address:

| Endpoint | Limit |
|----------|-------|
| `POST /api/inspector/status`, `GET /api/inspector/frames` | 120 per minute |
| `POST /api/inspector/show` | 60 per minute |
| `POST /api/inspector/delete-preview` | 30 per minute |
| `GET /api/media/search` | 20 per minute |

---

[Back to Docs](README.md) | [Main README](https://github.com/stevezau/media_preview_generator/blob/dev/README.md)
