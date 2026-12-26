---
title: Configuration & API Reference
heading: Configuration & API reference
description: Every Media Preview Generator setting, environment variable, path mapping and REST API endpoint, with defaults,
  request and response examples.
---

> [Back to Docs](README.md)

Install and setup steps are in [Getting Started](getting-started.md). Task walkthroughs and troubleshooting are in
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
it as seed values. After that, change settings in the web UI (the setup wizard and the Settings page).

The variables in [Infrastructure variables](#infrastructure-variables) are not copied. They stay active on every
start.

---

## Media servers

Add servers on the **Servers** page or with the REST API below. Every Plex, Emby and Jellyfin server is one entry in the
`media_servers` array of `settings.json`:

```json
{
  "id": "plex-household",
  "type": "plex",
  "name": "Household Plex",
  "url": "http://192.168.1.100:32400",
  "enabled": true,
  "auth": {
    "method": "token",
    "token": "..."
  },
  "verify_ssl": true,
  "timeout": 30,
  "libraries": [
    {"id": "1", "name": "Movies", "remote_paths": ["/data/movies"], "enabled": true, "kind": "movie"},
    {"id": "2", "name": "TV Shows", "remote_paths": ["/data/tv"], "enabled": true, "kind": "show"}
  ],
  "path_mappings": [
    {"remote_prefix": "/data", "local_prefix": "/media", "webhook_prefixes": []}
  ],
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
| `exclude_paths` | Rules, each `{"value": "...", "type": "path"\|"regex"}`. See [Exclude paths](#exclude-paths). |
| `server_identity` | Plex `machineIdentifier` or Emby/Jellyfin `ServerId`, saved when a connection test succeeds. Routes webhooks when you have several servers of one type. |
| `markers` | Intro & Credits block. See [Per-server settings](#per-server-settings-media_serversmarkers). |
| `loudness` | Plex loudness block (Plex only). See [Plex loudness](#plex-loudness). |
| `voice` | Plex voice activity block (Plex only). See [Plex voice activity](#plex-voice-activity). |
| `health_dismissals` | Setup Health check ids you dismissed. Set through the `previews-readiness/dismiss` routes, not the server `PUT`. |

`output` sets where and how previews are written:

| Key | Servers | Default | Notes |
|---|---|---|---|
| `plex_config_folder` | Plex | none | Plex config folder as this container sees it. Must be an absolute path that exists, or the save is refused. |
| `chapter_thumbnails` | Plex | `false` | JSON boolean (strings such as `"false"` and numbers are rejected). See below. |
| `adapter` | all | by server type | `plex_bundle`, `emby_sidecar` or `jellyfin_trickplay`. |
| `save_with_media` | Jellyfin | `true` | `false` writes trickplay into Jellyfin's config folder instead of next to the video. |
| `jellyfin_config_folder` | Jellyfin | none | Jellyfin's config folder as this container sees it. Used when `save_with_media` is `false`. |
| `webhook_public_url` | Plex | none | URL Plex posts to for the direct Plex webhook. Set by the register call. |

| Server | `auth.method` values | Extra fields |
|---|---|---|
| Plex | `token` (Plex sign-in produces it; stored as `auth.token`) | `output.plex_config_folder` |
| Emby | `password`, `api_key` | `auth.user_id`, `auth.access_token` |
| Jellyfin | `password`, `quick_connect`, `api_key` | `auth.user_id`, `auth.access_token` |

Chapter thumbnails are set in **Servers → Edit → Processing → Chapter thumbnails**. They add chapter images to
Previews jobs and update the chapter image references in Plex's database. They need a supported Plex database: the
local one, or a Plex database node beside a Plex on another machine. Intro & Credits can stay off. Supported: Plex Media
Server 1.43.4 or newer. Setup is in the [chapter thumbnail guide](guides.md#plex-chapter-thumbnails).

`GET /api/settings` returns the top-level Plex fields (`plex_url`, `plex_token`, `plex_config_folder`,
`selected_libraries`, `path_mappings`, `exclude_paths`) from the first Plex server. Write server settings through
`/api/servers`.

Sign in to a server with the setup wizard (Plex sign-in, Jellyfin Quick Connect, Emby user name and password). It sets
up one server. Add more on the Servers page.

### Exclude paths

In **Servers → Edit → Exclude paths**, add paths or folders to skip for previews. Each server has its own list
(`exclude_paths`). Rules match the local path, as this app sees the file after path mapping.

| Type | Matches |
|---|---|
| Path prefix | Any file under this folder. `/mnt/media/archive` skips everything under it. |
| Regex | The full local path against the pattern. `.*\.iso$` skips ISO files. |

Whole-library jobs and webhooks skip excluded items.

---

## Processing options

### Worker groups (`worker_groups`)

Edit worker groups in **Settings → Workers** or the setup wizard. The Dashboard's **Manage groups** button opens the
same page. Scheduling and scaling are in the [worker guide](guides.md#worker-groups-and-availability).

A group has a name, an on/off switch and weekly hours, and holds one member per device. Each member has its
own worker count and allowed job types.

| Group field | Rules |
|---|---|
| `id` | Unique. Letters, digits, `_` and `-`. Up to 80 characters. Starts with a letter or digit. |
| `name` | 1-80 characters. |
| `enabled` | Boolean. A disabled group keeps its saved counts and provides no capacity. |
| `availability` | `{"mode":"always","windows":[]}` or `{"mode":"scheduled","windows":[...]}`. A scheduled group needs at least one window. |
| `availability.windows[]` | `days` (0 = Monday to 6 = Sunday, the day the window starts), `start` and `end` (`HH:MM`, different from each other). Up to 32 windows per group. Times use the app timezone. Overnight windows are allowed. |
| `members` | At least one member. One CPU member and one member per GPU. |

| Member field | Rules |
|---|---|
| `id` | Unique within the group. Same character rules as the group `id`. |
| `resource` | `cpu` or `gpu`. |
| `device` | GPU device identifier for a GPU member. `null` for CPU. |
| `count` | Integer 1-64. Remove the member to use zero. |
| `job_types` | At least one of `previews`, `intro_credits`, `loudness`, `voice`. GPU members can't take `loudness` or `voice`. |
| `node` | The `id` of a [node](#nodes) whose CPU or GPU runs this member's workers. Leave it out for this app's own devices. One member per device on each machine. |

Limits:

- Up to 64 groups. An empty list means no workers.
- Overlapping windows in one group form a union. Different groups and devices add their counts.
- A save is refused when the weekly peak would exceed 64 CPU workers or 64 GPU workers on one machine (this app, or any
  one node).

## Nodes

Nodes are other machines that run work for this app. Add them on the **Nodes** page. Setup is in
[Use another machine's GPU](remote-nodes.md) and the [nodes guide](guides.md#remote-nodes). A worker node runs the files sent
to it. A Plex database node opens Plex's database for a Plex on another machine, on Windows or on macOS. Nodes are stored in
`settings.json["nodes"]`:

| Field | Rules |
|---|---|
| `id` | Set by the app. Worker group members (`node`) and Plex servers (`markers.plex.agent.node_id`) refer to it. |
| `node_uid` | The id the machine reported last. Set by the app, not posted. Each request to a Plex database node names it, so a different machine answering at the same address and key refuses the request and writes nothing. |
| `name` | 1-80 characters, no line breaks, tabs or hidden characters. Unique: names that look the same (`Café`, `CAFÉ`) count as one. |
| `url` | `http` or `https` address, for example `http://nuc.lan:9494`. A trailing `/` is dropped and the scheme and host are lower-cased. `400` for a query string, fragment, user name, password or an unusable host name. |
| `key` | The node's key: its `NODE_KEY`, or the key it printed in its log on first start. Up to 200 printable ASCII characters, no spaces. Never returned or logged. Posting `****`, or leaving it out, keeps the stored key. |
| `enabled` | Boolean. A node that is off is never checked and gets no work. |
| `path_mappings` | Up to 50 rows of `{"app_prefix", "node_prefix"}`: a folder as this app sees it (starts with `/`) and the same folder as the node sees it. |
| `added_at` | When the node was added. |

`nodes_revision` goes up by one on every change. A node used by a worker group member or a Plex server can't be removed
(`409`, naming what uses it).

### A node's own settings

Environment variables of the node's container: this app's image started with `MODE=node`, or the
[Plex database node](#plex-marker-agent) image. See the [nodes guide](guides.md#remote-nodes).

| Variable | Default | What it does |
|---|---|---|
| `MODE` | | `node` starts the app's image as a node instead of the app. |
| `NODE_NAME` | the hostname | The name the node reports. Add node suggests it. |
| `NODE_ROLES` | `worker` | `worker`, `plex_db`, or both: `worker,plex_db`. |
| `NODE_KEY` | made on first start | The key the app sends: 16-200 printable ASCII characters, no spaces. Without it the node makes one, keeps it in `/config/node.json` and prints it once in its log. |
| `NODE_HOST` | `0.0.0.0` | The address the node listens on inside the container. `::` listens on IPv6 only. |
| `NODE_PORT` | `9494` | The port the node listens on inside the container. Change the published port (`-p`) to match. |
| `NODE_TEMP_DIR` | `/tmp/mpg-node` | Where a worker node makes a folder for each file it is sent. Point it at a bigger or faster disk, or at a volume in a read-only container. |
| `FILE__<NAME>` | | Sets `<NAME>` to the contents of the file it names (a Docker secret), for example `FILE__NODE_KEY=/run/secrets/node_key`. |
| `PUID` / `PGID` | `1000` | The user the node runs as. It must read your media and, for the Plex database role, own Plex's database. The Plex database image reads them only through its compose file. With `docker run`, use `--user <uid>:<gid>`. |
| `PLEX_CONFIG_DIR` | | Plex database role: Plex's config folder as the container sees it. The database path is derived from it. |
| `CONFIG_DIR` | `/config` | The node's own folder: its id, its key and the loudness undo record. Mount it so they survive an update. |
| `LOG_LEVEL` | `INFO` | How much the node logs. `DEBUG` logs more. |

### Per-GPU tuning (gpu_config)

**Settings → Processing options → GPU device tuning** sets **FFmpeg threads per worker** for each detected GPU. Worker counts
belong to worker groups. Each `gpu_config` entry has:

| Field | Type | Description |
|-------|------|-------------|
| `device` | string | GPU device identifier, for example `/dev/dri/renderD128`. |
| `name` | string | Display name, for example "Intel UHD Graphics 630". |
| `type` | string | `nvidia`, `intel`, `amd`, `apple`. |
| `ffmpeg_threads` | int | CPU threads each GPU worker's FFmpeg may use. 0-32, `0` = no cap. Default `2`. |
| `enabled`, `workers` | | Ignored for allocation. Use worker groups. |

### Other processing settings

These are the top-level keys `POST /api/settings` accepts, besides `frame_reuse`, `markers` and the webhook keys
(see [Webhook settings](#webhook-settings)). Other keys are ignored. `plex_url`, `plex_token`, `plex_verify_ssl`,
`plex_config_folder`, `selected_libraries`, `path_mappings` and `exclude_paths` are written to the first Plex server.
A `plex_url` with another scheme, host or port than the saved one needs `plex_token` in the same request, or the save
is refused. `plex_name` names that server when the same save creates it or changes its URL; a blank one is ignored.

| Setting | Settings page | Default | Description |
|---------|---------------|---------|-------------|
| `cpu_threads` | none | `1` | Total CPU workers, 0-64. A post changes the one CPU member of the worker groups; `400` when several groups use CPU workers or the member shares a group. |
| `gpu_threads` | none | `1` | Total GPU workers. Integer. Same rules as `cpu_threads`. |
| `incoming_job_priority` | Processing options → Job execution → Incoming job priority | `high` | Priority of jobs this app creates from webhooks and Recently added scans. `high`, `normal`, `low` (or `1`, `2`, `3`). |
| `loudness_nice_level` | Processing options → Job execution → Loudness analysis priority | `10` | How far loudness analysis FFmpeg yields the CPU to previews and Intro & Credits detection. 0-19. `0` runs at the same priority. Applies to the next file analysed, on worker nodes too. |
| `webhook_retry_count` | Processing options → Retry policy → Retry count | `5` | Attempts for files a server hasn't indexed yet. 0-10. `0` turns retries off. |
| `webhook_retry_delay` | Processing options → Retry policy → Initial retry delay | `30` | Base delay in seconds. 10-300. At 30, retries wait 1 min, 2 min, 5 min, 15 min, then 1 h. |
| `auto_requeue_on_restart` | Processing options → Restart recovery → Restart interrupted jobs | `true` | Resume jobs that were running or Pending when the app stopped. When `false` they're marked failed, webhook jobs still in their delay included. Jobs waiting for worker capacity come back either way. |
| `requeue_max_age_minutes` | Processing options → Restart recovery → Max restart age | `720` | Jobs last active more than this many minutes before the app stopped aren't restarted and are marked failed. Time the app was stopped doesn't count. 5-1440. |
| `scan_workers` | Processing options → Library scanning → Files checked at once | `0` (Auto) | Full library jobs: how many files are checked in parallel for an existing preview. This is light disk reading and adds no FFmpeg or GPU load. `0` = Auto (`max(32, workers)`). Otherwise 1-256. Lower it on a single spinning disk. |
| `thumbnail_interval` | Processing options → Thumbnails | `10` | Seconds between preview images. 1-60. |
| `thumbnail_quality` | Processing options → Thumbnails | `4` | Preview quality 1-10, passed to FFmpeg as `-q:v`: lower = better quality and larger files. FFmpeg's JPEG encoder treats 1 as 2, so 2 is the best. |
| `tonemap_algorithm` | Processing options → Thumbnails → HDR tone mapping | `hable` | `hable`, `reinhard`, `mobius`, `clip`, `gamma` or `linear`. |
| `routing_rules` | Processing options → Routing rules | `{"dolby_vision": true, "hdr": false}` | Which [routing rules](guides.md#routing-rules) are on, by rule id. GET lists every rule. A POST can name some rules and the others keep their state. An unknown rule id, or a value that isn't `true` or `false`, returns `400`. |
| `selected_libraries` | Servers → Edit → Libraries | all | Plex library ids. The per-server `libraries[].enabled` switches take precedence. |
| `log_level` | Logging | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. |
| `log_rotation_size` | Logging → Rotation size | `10 MB` | Size at which the log file rotates. |
| `log_retention_count` | Logging → Retention | `5` | Rotated log files kept. |
| `job_history_days` | Logging → Job history → Keep history for | `30` | Days finished jobs are kept. |
| `config_backup_keep` | Backups → Backups to keep per file | `10` | Snapshots kept per config file. 1-100. |
| `config_backup_max_age_days` | Backups → Drop backups older than | `0` | Drop snapshots older than this many days. `0` turns age pruning off. 0-365. |
| `exclude_paths` | Servers → Edit → Exclude paths | none | See [Exclude paths](#exclude-paths). |

Set `sort_by` when you start a job or schedule (**Start new job** or the schedule form). A job or schedule with no
value uses `newest`.

| `sort_by` | Order |
|---|---|
| `default` | Server order. |
| `newest` | Newest added to the library first (Plex, Emby and Jellyfin). |
| `oldest` | Oldest added to the library first. |
| `random` | Shuffles the selected libraries and servers together. |

Parallel checks and workers can start or finish files out of order.

### Per-job media filters

**Start new job → Filter media** and scheduled **Whole library** jobs can limit the media selected. The filters work for
every job type. They are optional, default to unrestricted and are stored in the job's or schedule's `config`, not in
global settings.

| Key | Type | Meaning |
|---|---|---|
| `added_filter` | string | `all` (default), `last_days` or `date_range`. |
| `added_last_days` | integer | Required for `last_days`. Positive. The window is calculated once when the job starts. |
| `added_from`, `added_to` | `YYYY-MM-DD` | Required for `date_range`. Both dates are included, in the app's timezone (`TZ` or the container's local timezone). |
| `latest_seasons` | integer or `null` | TV only. Positive. Keeps the most recent N distinct season numbers of each show in each selected server library. `null` or omitted keeps all seasons. Season 0 (Specials) is excluded while the filter is on. Movies are unaffected. |
| `movie_year_from`, `movie_year_to` | integer or `null` | Movies only. Inclusive release years 1-9999. Either may be omitted. Episodes are unaffected. |

Rules:

- The added date is the server's catalog date (`addedAt` on Plex, `DateCreated` on Emby and Jellyfin), not the release
  date or the file's modification time.
- Filters that apply to an item combine with AND. The latest seasons are chosen before the added-date filter and before
  existing previews are checked. If the latest seasons have no matches, no files are selected for that show.
- Items missing the metadata an active filter needs are excluded. The job log gives the excluded counts.
- Changing the library selection in the UI clears filters for media types no longer selected. **Clear** removes all
  filters.
- Filters apply to whole-library jobs only. **Process a file or folder**, webhooks and Recently added schedules keep their
  own selection rules.
- `POST /api/markers/jobs`, `POST /api/loudness/jobs` and `POST /api/voice/jobs` take the same keys in an optional `scan_filters` object.
- A relative window on a schedule is recalculated for each run. A saved date range stays fixed.
- `sort_by` applies to Previews, loudness and voice activity jobs. Intro & Credits keeps each season together.
- Invalid values return `400` before a job or schedule is saved. Days and season counts must be positive JSON integers
  (not strings, booleans or fractions). A date range needs both valid dates in order. A year range needs
  `movie_year_from` <= `movie_year_to`. Fields of an inactive added-date mode are cleared. Saving a Recently added
  schedule clears all filters.

### Frame reuse (`frame_reuse`)

Keeps extracted frames so a second server or webhook for the same file doesn't run FFmpeg again. Set under **Settings →
Processing options → Frame cache across servers**.

| Field | Default | Description |
|-------|---------|-------------|
| `enabled` | `true` | Turns cross-server frame reuse on or off. Off keeps frames for 10 minutes only, so retries and webhooks that arrive together still share one FFmpeg run. |
| `ttl_minutes` | `60` | How long frames stay in the cache. Minimum 1. |
| `max_cache_disk_mb` | `2048` | Disk cap for the cache in MB. Oldest entries go first. Minimum 64. |

A `POST /api/settings` can name some of these keys in `frame_reuse`. The others keep their value.

Frames are reused only when they were extracted with the current thumbnail interval, quality and HDR tone-mapping
settings. After you change one, the next job extracts fresh frames. Previews already on disk need **Regenerate**.

When a GPU worker can't process a file (unsupported codec, hardware accelerator error, driver crash), the file goes to
another GPU that hasn't tried it. When no GPU is left, the last worker retries on the CPU and the UI shows a warning
badge with the reason.

---

## Environment variables

### Infrastructure variables (always active) <a id="infrastructure-variables"></a>

These are not copied to settings.json and stay in effect:

| Variable | Default | Description |
|----------|---------|-------------|
| `CONFIG_DIR` | `/config` | Directory for settings.json, auth and schedules. |
| `WEB_PORT` | `8080` | Web server port. |
| `PUID` | `1000` | User ID (Unraid: `99`). |
| `PGID` | `1000` | Group ID (Unraid: `100`). |
| `TZ` | Host | Timezone, for example `America/New_York`. |
| `UMASK` | `022` | File permission mask for the files the app and a node write, previews included. `002` makes them group-writable. |
| `CORS_ORIGINS` | `*` | Allowed CORS origins, comma-separated. |
| `HTTPS` | `false` | Marks session cookies secure. Set `true` when the app is served over HTTPS. |
| `WEB_AUTH_TOKEN` | Auto-generated | A fixed access token. Overrides the token set in the wizard. |
| `AUTH_METHOD` | `internal` | `proxy` lets your reverse proxy sign users in. `external` turns built-in sign-in off. See [Reverse proxy sign-in](#reverse-proxy-sign-in-auth_methodproxy) and [External authentication](#external-authentication-auth_methodexternal). |
| `AUTH_PROXY_SECRET` | none | Required with `AUTH_METHOD=proxy`: a random string of at least 32 characters that only your proxy sends. |
| `AUTH_PROXY_SECRET_HEADER` | `X-MPG-Proxy-Secret` | Header your proxy puts `AUTH_PROXY_SECRET` in. |
| `AUTH_PROXY_USER_HEADER` | `Remote-User` | Header your proxy's sign-in (Tinyauth, Authelia, Authentik) puts the user name in. |
| `AUTH_PROXY_LOGOUT_URL` | none | Your proxy's sign-out page, for example `https://auth.example.com/logout`. With `AUTH_METHOD=proxy` or `external`, **Sign out** opens it after ending this app's session. |
| `FLASK_SECRET_KEY` | Auto-generated | The session signing key. Saved to `/config/flask_secret.key` when not set. Set it only to keep a fixed key across rebuilds. |
| `LOG_FORMAT` | `pretty` | Log output format. `json` writes one JSON object per line, for log shippers such as Loki or Datadog. |
| `PLEX_DATA_ROOT` | `/` | Limits where Plex config folders can be validated. Set it to, for example, `/plex` to refuse anything outside that folder. |
| `MEDIA_ROOT` | `/` | Same as `PLEX_DATA_ROOT`, for media paths (manual jobs, the Inspector, media folder checks, webhook files). A webhook path outside it is not processed. The folder picker still lists other folders. |
| `RATELIMIT_STORAGE_URL` | `memory://` | Backend for rate-limit counters. The in-memory default suits a single container. |
| `REQUESTS_CA_BUNDLE` | Built-in list | A certificate file the app trusts for https instead of its built-in list, for example a [node behind https](guides.md#a-node-behind-a-reverse-proxy) or a Plex, Emby or Jellyfin server with your own certificate. The server's address must be a name or IP the certificate covers. Keep the public authorities in it: it applies to every https connection. |
| `CONFIG_BACKUP_KEEP` | `10` | Snapshots kept per config file, until you set it in **Settings → Backups**. 1-100. |
| `CONFIG_BACKUP_MAX_AGE_DAYS` | `0` | Drop snapshots older than this many days (`0` = off), until you set it in **Settings → Backups**. 0-365. |

Docker starts the web server (gunicorn) on `WEB_PORT`.

For development only: `DEV_RELOAD=true` starts gunicorn with live reload. `MEDIA_PREVIEW_TEXTDET_MODEL` and `MEDIA_PREVIEW_TEXTREC_MODEL` override the paths of the on-screen credit text models (defaults `/app/models/ch_PP-OCRv4_det_infer.onnx` and `/app/models/latin_PP-OCRv5_rec_mobile.onnx`). `MEDIA_PREVIEW_TEXTREC_SCRIPT_DIR` is the folder holding the Chinese/Japanese and Korean models (default `/app/models`). Without them, credits are read in Latin script only.

### Reverse proxy sign-in (AUTH_METHOD=proxy)

Use this when a proxy with its own sign-in (Tinyauth, Authelia, Authentik) sits in front of the app and port 8080 also
has to stay reachable, for example for Sonarr and Radarr webhooks. People who come through the proxy skip the access
token sign-in. Anyone who reaches port 8080 directly still needs the token.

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

With nginx, add `proxy_set_header X-MPG-Proxy-Secret "<your secret>";` to the `location` that proxies to the app. Other
proxies set one request header the same way. If your sign-in sends the user name in a different header (Authentik uses
`X-authentik-username`), set `AUTH_PROXY_USER_HEADER` to it.

- A request is signed in only when it carries the secret and a user header. The user header alone does nothing.
- The secret only proves a request came through your proxy. Your proxy must remove any user header the visitor sent and
  must not add the secret on paths it lets through without sign-in.
- This app refuses to start when `AUTH_PROXY_SECRET` is missing or shorter than 32 characters.
- Webhooks, the CSRF token and the access token for scripts work as with built-in sign-in (see
  [Authentication](#authentication)).
- **Sign out** ends this app's session, but the proxy signs you straight back in. Set `AUTH_PROXY_LOGOUT_URL` to your
  proxy's sign-out page so **Sign out** opens it. Without it, sign out at your proxy.

### External authentication (AUTH_METHOD=external)

Use this when a reverse proxy (Authelia, Authentik, Caddy Security, nginx basic auth) or a VPN (Tailscale, WireGuard)
already controls access. It turns the built-in sign-in screen off:

```yaml
environment:
  - AUTH_METHOD=external
```

- All browser and API requests count as signed in.
- Webhooks still need the webhook secret.
- Browser requests that change data still need the CSRF token, and scripts send the access token (see
  [Authentication](#authentication)).
- The setup wizard still runs on first start.
- **Sign out** opens `AUTH_PROXY_LOGOUT_URL` when it is set. Without it, sign out at your proxy or VPN.
- Removing the variable, or setting it to `internal`, turns built-in sign-in back on at once.

> [!CAUTION]
> Use `AUTH_METHOD=external` only when a proxy or VPN already controls access. Anyone who can reach port 8080 has full
> access, including people who bypass your proxy. If that port has to stay open, use `AUTH_METHOD=proxy`.

### Variables copied on the first start

On the first start these variables are copied into settings.json. After that, settings.json is the source. The Plex
variables end up on the Plex server's entry, where you change them on the Servers page:

- `PLEX_URL`, `PLEX_TOKEN`, `PLEX_CONFIG_FOLDER`, `PLEX_VERIFY_SSL`, `PLEX_TIMEOUT`
- `PLEX_BIF_FRAME_INTERVAL` / `THUMBNAIL_INTERVAL`, `THUMBNAIL_QUALITY`, `TONEMAP_ALGORITHM`, `CPU_THREADS`
- `TMP_FOLDER`, `LOG_LEVEL`
- `PLEX_VIDEOS_PATH_MAPPING`, `PLEX_LOCAL_VIDEOS_PATH_MAPPING` (see [Path mappings](#path-mappings))
- `GPU_SELECTION`, `GPU_THREADS`, `FFMPEG_THREADS`, `PLEX_LIBRARIES` seed the saved GPU list, worker groups, per-GPU
  `ffmpeg_threads` and the library selection. They log a warning at startup.

`REGENERATE_THUMBNAILS`, `SORT_BY`, `NICE_LEVEL` and `FALLBACK_CPU_THREADS` have no effect. Choose **Regenerate** and
**Processing order** when you start a job, and set **Loudness analysis priority** under **Settings → Processing options**.

---

## Webhook settings

Settings for automatic previews when media is imported or added. Manage them on the **Automation** page (Triggers tab).
The setup steps are in [Webhook Integration](guides.md#webhook-integration).

| Setting | Default | Web UI | Description |
|---------|---------|--------|-------------|
| `webhook_enabled` | `true` | Yes | Turns webhook processing on or off. |
| `webhook_delay` | `60` | Yes | Default wait before a webhook job starts, in seconds. The slider allows 10-300, the API 1-3600. A `delay` URL parameter overrides it. See [Webhook delay parameter](#webhook-delay-parameter). |
| `webhook_secret` | empty | Yes | Secret for webhook authentication. Falls back to the access token. Registering the Plex webhook makes one if empty. In `POST /api/settings`, `null` removes it and an empty string keeps it. |
| `webhook_retry_count` | `5` | Processing options → Retry policy | See [Other processing settings](#other-processing-settings). |
| `webhook_retry_delay` | `30` | Processing options → Retry policy | See [Other processing settings](#other-processing-settings). |

The direct Plex webhook (`/api/webhooks/server/{server_id}`) needs Plex Pass on the server-owner account and is set up per
Plex server.
Its public URL is stored in that server's `output.webhook_public_url` and set by
`POST /api/settings/plex_webhook/register`.

Webhook processing respects each server's enabled libraries. Paths outside them are ignored.

A Recently added scan is a schedule type. Create one on the Automation page (Schedules tab) with **Files →
Recently added** (see [Schedules endpoints](#schedules-endpoints)).

> [!IMPORTANT]
> The direct Plex webhook and Recently added schedules trigger only on new library items (a new `ratingKey`). They don't
> detect an in-place file upgrade, because Plex keeps the same item when Sonarr or Radarr replaces a file. Use the Sonarr
> and Radarr webhooks (they fire on `On Upgrade`) for that.

`/webhooks` and `/schedules` redirect to the Automation page.

---

## Intro & Credits

Intro & Credits writes intro and credits markers to Plex, Jellyfin and Emby. It is off by default. Setup and
troubleshooting are in the [Intro & Credits guide](guides.md#intro--credits).

### Global settings (`settings.json["markers"]`)

Shared detection settings. Set them in **Settings → Intro & Credits**.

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
| `credits_window` | object | `{"tv_s": null, "movie_s": null}` | **Settings → Intro & Credits → Advanced → Where to look for credits.** How far from the end of a file on-screen credit text is searched for. `tv_s` applies to TV episodes, `movie_s` to movies and files of unknown kind. Each is `null` (Automatic: at least the last 450 s of an episode and 900 s of a movie, or the last tenth of a longer file) or one of `300`, `600`, `900`, `1200`, `1800` seconds. Anything else is refused with a `400` naming the key. |
| `sources` | array | see above | Evidence sources in checking and precedence order. Reordering in the UI reorders this array. |
| `sources[].id` | string | | `chapters`, `theintrodb`, `introdb`, `skipdb`, `season_audio`, `credits_text` or `server_markers`. `credits_text` runs where text detection is available and decides credits alone. `season_audio` runs where ffmpeg has chromaprint and decides an intro alone when nothing else answers. The show's name on screen, IntroDB, TheIntroDB or the show's other episodes have to confirm an opening of 10 to 20 seconds at the very start of the file first. `GET /api/markers/sources/local` reports both. |
| `sources[].enabled` | bool | `true` | `theintrodb` is `false` by default. |
| `sources[].api_key` | string | `""` | `theintrodb` only, optional. `GET` and `POST /api/settings` mask a set key as `****`. Posting `****` keeps the stored key. The key is never logged. |
| `sources[].share` | bool | `false` | `theintrodb` only. Sends this app's own markers to TheIntroDB under your key. Needs a key and the source turned on. Must be `true` or `false`. |
| `sources[].share_mode` | string | `"sure"` | `theintrodb` only. `sure` sends times from chapters in the file and times you set (chapter times wait 24 hours). `mine` sends only times you set in the Inspector. Omitting either field keeps the stored value. |

`credits_window` notes:

- A key left out means Automatic. A partial post merges over the stored value. A stored value that isn't valid reads as
  Automatic.
- A longer window decodes longer for every file. A window you choose also lets credits start that far before the end
  even where the last-quarter-of-the-file rule would refuse them. A movie's credits may start at most 900 s before the
  end, or a tenth of the file's length on a longer film; a movie window above that raises the cap to the window.
- Changing the window decides files again.

A `publish_when` key in a saved or posted `markers` block is ignored.

How the sources are weighed against each other is in the [Intro & Credits guide](guides.md#intro--credits). To redo
older results after an update, choose **Redo them** on the card in the bell, or **Redo** under **Settings → Intro &
Credits** ([After an upgrade, will files be redone?](faq.md#after-an-upgrade-will-files-be-redone)).

### Per-server settings (`media_servers[].markers`)

Whether a server receives markers. Set them in **Servers → (server) → Edit → Processing → Intro & Credits tab**.
`library_ids` is set in the **Intro & Credits** column of the Libraries tab (shown while `enabled` is on). It is separate
from the Previews column (`libraries[].enabled`).

```json
{
  "enabled": false,
  "library_ids": null,
  "plex": {
    "db_write_confirmed_at": null,
    "on_plex_redetect": "restore",
    "agent": {"enabled": false, "node_id": null}
  }
}
```

An Emby server's block has `"emby": {"on_emby_redetect": "restore"}` in place of `plex`.

| Key | Type | Default | Notes |
|---|---|---|---|
| `enabled` | bool | `false` | On a Plex server, setting `true` needs `plex.db_write_confirmed_at` already set or in the same request (`400` otherwise). |
| `library_ids` | array of strings or `null` | `null` | `null` = every library except sports libraries (matched by the whole word "sport" or "sports" in the name) and Plex Photo libraries. An explicit list is used as given, except that Photo libraries are always skipped. |
| `plex` | object | | Plex servers only. |
| `emby` | object | | Emby servers only. |
| `emby.on_emby_redetect` | `"restore"` or `"keep_emby"` | `"restore"` | **When Emby has its own markers.** `restore` ("Use this app's markers") has the Media Preview Bridge for Emby plugin replace them. `keep_emby` ("Keep Emby's") keeps Emby's markers of a type and shows this app's markers only for the other types. |
| `plex.db_write_confirmed_at` | ISO-8601 timestamp or `null` | `null` | Set when you accept the one-time "Send intro & credits markers to Plex?" confirmation. Clearing it while `enabled` stays `true` is refused (`400`). Send `enabled: false` in the same `PUT` to revoke. |
| `plex.on_plex_redetect` | `"restore"` or `"keep_plex"` | `"restore"` | **When Plex has its own markers.** `restore` ("Use this app's markers") writes this app's markers over Plex's. `keep_plex` ("Keep Plex's") keeps Plex's markers of a type until you switch back to `restore` or Plex has none of that type. |
| `plex.agent` | object | `{"enabled": false, "node_id": null}` | **Edit → Connection → Plex database.** The [Plex database node](#plex-marker-agent) that opens this Plex's database, for a Plex on another machine, on Windows or on macOS. Address and key are on the node's record in [`nodes`](#nodes). |
| `plex.agent.enabled` | bool | `false` | `false`: this app opens Plex's database. `true`: the node named by `node_id` does, for Intro & Credits, chapter thumbnails, loudness, voice activity and Library Health counts. Needs `node_id` (`400`: "Choose the node that opens this Plex server's database before turning it on"). The database write confirmation still applies. |
| `plex.agent.node_id` | string or `null` | `null` | The `id` of a node in `nodes`. A newly chosen node must be on the Nodes page and, once it has answered, have its Plex database role on (`400` otherwise). Kept while `enabled` is `false`. |

Notes on the two re-detect settings:

- Each is decided per type (intro, credits) and remembered per server item.
- A marker you adjust or lock in the Inspector overrides the setting for its type. It is written over the server's own
  marker, and the row says "Replaced Plex's own marker…" or "Replaced Emby's own marker…".
- With `keep_plex`, markers on an item this app has no record of (a first publish, a reset marker store, a re-added
  server) count as Plex's and are kept. A type whose Plex markers can't be right for the file (they start or end after the
  file does, or have no length) is never kept: this app's markers are written.
- Plex markers made for an earlier file at the same path are replaced when the file gives an answer and kept when it
  gives none. The row says, for example, "Replaced Plex's intro: it was detected for an earlier file".
- Row messages for kept markers: "Keeping Plex's credits", "1 marker(s); keeping Plex's credits",
  "1 marker(s); keeping Emby's intro".
- Markers that are gone are written again either way.

### Plex database node <a id="plex-marker-agent"></a>

The container for a Plex on another machine (`nodes/plex-db/`, image `ghcr.io/stevezau/plex-marker-agent`), or the
[Windows program](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/windows/README.md) for Plex on
Windows, or the [macOS program](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README.md) for Plex on a Mac. Add it on the Nodes page and choose it per server in `plex.agent`. Setup, the compose file and version rules are
in its [README](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/plex-db/README.md). It takes the
variables in [A node's own settings](#a-nodes-own-settings), plus:

| Variable | Notes |
|---|---|
| `AGENT_TOKEN` | Alternative name for `NODE_KEY`. Used when `NODE_KEY` isn't set. |
| `AGENT_PORT` | Alternative name for `NODE_PORT`. Used when `NODE_PORT` isn't set. |
| `PLEX_CONFIG` | Compose only. Plex's config folder on the node's host, mounted at `/plex`. Required. |
| `AGENT_BIND` | Compose only. The host address to publish on. Default `0.0.0.0`. |

A request or answer whose key or protocol doesn't match is refused before anything is written.

### Jobs

Intro & Credits jobs have `kind` `intro_credits` and share the queue, priorities, pause and cancel of other jobs (see
[Jobs endpoints](#jobs-endpoints)). The job's `config` holds:

| Key | Type | Notes |
|---|---|---|
| `kind` | `"intro_credits"` | |
| `source` | string | What created the job: `manual`, `schedule`, `inspector`, `inspector_season` (Season view **Publish**), `season`, `reconcile` (Check servers), `recently_added`, or a webhook source name (`sonarr`, `radarr`, `plex`, `retry`, and so on). |
| `libraries` | `[{"server_id", "library_id"}]` | Libraries to enumerate. Empty with no `file_paths` = every library Intro & Credits goes to. |
| `file_paths` | array of strings | Explicit files or folders instead of libraries. |
| `follows_job_id` | string or `null` | On a job that follows a Recently added preview job: that job's id. |
| `force` | bool | Re-detect files already decided, asking every source again. |
| `server_id` | string | Present on a job pinned to one server. It publishes there only. |
| `retry_attempt` | int | Present on a retry job: which retry (from 1). |
| `verify` | bool | Present on a verify job: the delayed check of files published after they were replaced. |
| `reconcile` | bool | Present on a Check servers job. |
| `retry_not_before` | ISO-8601 timestamp | On a Pending retry or verify job: when it is due. It survives a restart. |
| `paused_by_schedule` | bool | Set when a schedule's stop time paused the job. That schedule's next start, or **Run now**, resumes it. **Resume** does when the schedule no longer will. |

Retries cover files not yet on disk, not yet in a server's library, a Jellyfin that couldn't add a new preview when asked
(no answer, or a server error), or a Plex whose Plex Pass check didn't answer. After two requests to a Jellyfin time out in
a row, the app stops asking it about files for 30 seconds; new previews are saved and retried.
They use `webhook_retry_count` and `webhook_retry_delay`, with at most 500 files per retry job. A job that publishes to
replaced files also queues one verify job ("Verify: …"), unless `webhook_retry_count` is `0`. Only jobs for files a sender gave (webhooks and retries) queue one, not manual, Inspector or library jobs. A job that finishes with a
failed read-back of a server warns `Couldn't check what N file(s) show on <server>`. A job where an online source's daily
budget ran out warns once per source and queues no retry for it. The next job asks that source again.

**Check servers** (`reconcile: true`, `source: "reconcile"`, named "Intro & Credits · Check servers") is created by
`POST /api/markers/reconcile` and by a built-in daily job (04:30 by default) while Intro & Credits is on anywhere. It
waits while processing is paused. Its priority is LOW unless the request sets one. Only one runs or waits at a time:
asking again returns that job. Items whose last publish failed aren't read back. Their files are listed 1 day after the failure, then 2, 4, 8 and 16 days after each retry that fails, with at most 5 retries per failure. A success starts the count over. It reads back the items this app published on each enabled server with Intro & Credits on,
and queues the files whose markers are missing, replaced or changed, at most 500 files per run. When more wait, the job
warns "N more changed file(s) are checked on a later run". Other warnings: `Skipped <server>: <reason>`,
`Couldn't check <server>`, `Couldn't check <server>: no connection to it`, `Couldn't read what N item(s) show on <server>`.
With nothing to list it completes at once ("Every server checked still shows what this app published"). The behaviour is
described in the [Intro & Credits guide](guides.md#check-servers).

### Outcome keys

Per-file outcomes, shown in the job's Files panel and progress breakdown:

| Key | Label | Meaning |
|---|---|---|
| `markers_published` | Markers written | The job changed what at least one server shows. The reason names any other marker type that wasn't found. |
| `markers_up_to_date` | Up to date | Every enabled server already showed these markers (read back before saying so). |
| `markers_waiting` | Waiting | A server hasn't indexed the file yet, or Plex didn't answer its Plex Pass check. |
| `markers_none` | No markers found | No source found an intro or credits for this file, or nothing confirmed one. The server row's message gives the reason. |
| `markers_no_owners` | No server with Intro & Credits on | No enabled server with Intro & Credits on holds this file. |
| `skipped_file_not_found` | Not found | The file isn't on disk. |
| `markers_skipped` | Skipped | Every server that owns this file can't take markers right now (see the [capability states](guides.md#troubleshooting-intro--credits)), or the file is a trailer or other extra (reason "Extras aren't checked for markers"). |
| `failed` | Failed | Processing failed. |
| `partly_failed` | Partly failed | At least one server shows the markers and another server failed. |

Each server row uses the statuses `markers_written`, `markers_up_to_date`, `markers_skipped`, `markers_waiting`,
`failed` and `markers_none`. The file's overall outcome is the first that applies: any server failed (`partly_failed` when another server was written or is up to date, else `failed`), any server waiting
with a retry queued, any written, any waiting, any up to date, any with nothing to publish, otherwise skipped.

Extras are never checked: a file with a Plex extra suffix (`-trailer`, `-featurette`, `-behindthescenes`, `-deleted`,
`-interview`, `-scene`, `-short`, `-other`, `-sample`) or directly inside an extras folder (`Trailers`, `Featurettes`,
`Extras`, `Behind The Scenes`, `Deleted Scenes`, `Interviews`, `Scenes`, `Shorts`, `Other`, `Samples`) is
`markers_skipped`.

### Decided-by counts

An Intro & Credits job's `progress.marker_sources` counts the files each source decided, per marker type. It appears in
`GET /api/jobs/{id}` and the live `job_progress` event, and is `null` on other jobs and until the first file finishes:

```json
{"intro": {"chapters": 40, "theintrodb+skipdb": 6}, "credits": {"chapters": 40, "credits_text": 9, "theintrodb+server_markers": 3}}
```

A file counts once per decided marker type, under its sources joined with `+` in your source order. A marker set by a
chapter counts as `chapters`. Markers already on servers appear as `server_markers` only when they were the one other
opinion a single source needed. Your own marker is `user`. The Dashboard shows these as **Decided by**, biggest group
first, at most five groups per type (the rest add up under "other").

Any job's `progress.cpu_fallback_files` counts the files a GPU worker ran on the CPU because its GPU failed (`0` when
none did). The job summary shows it as "N files ran on the CPU because the GPU failed".

### Intro & Credits endpoints

All need the access token or a signed-in session. From a browser, `POST` and `DELETE` routes also need the CSRF token
(see [Authentication](#authentication)).

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/markers/jobs` | Start an Intro & Credits job. |
| GET | `/api/markers/servers/{server_id}/status` | This server's Intro & Credits status (Edit tab). |
| GET | `/api/markers/sources/usage` | Today's online lookup usage per source. |
| GET | `/api/markers/item` | Inspector data for one file (see also [Inspector endpoints](#inspector-endpoints)). |
| POST | `/api/markers/item/redetect` | Re-run Intro & Credits for one file, asking every source again. |
| POST | `/api/markers/item/use-ours` | Send this app's markers for one file to every server, or go back to each server's own setting. |
| POST | `/api/markers/item/forget` | Clear everything found for one file, locked markers included, and read it again. |
| POST | `/api/markers/item/remove-server-markers` | Delete the markers a Plex server shows of its own for one file, then read it again. |
| POST | `/api/markers/item/markers` | Save your own markers for one file, lock them and publish to every owning server. |
| DELETE | `/api/markers/item/markers` | Unlock one or more marker types of one file. |
| GET | `/api/markers/season` | Inspector Season view data for one episode's season. |
| POST | `/api/markers/season/publish` | Start an Intro & Credits job for the episodes of one episode's season. |
| GET | `/api/markers/sources/local` | Whether season audio matching and on-screen credit text can run in this container. |
| POST | `/api/markers/reconcile` | Start Intro & Credits · Check servers. |

The Edit tab's Install and Update buttons for Jellyfin and Emby call `POST /api/servers/{id}/install-plugin` (see
[Servers endpoints](#multi-media-server-endpoints)).

#### POST /api/markers/jobs

**Request:** `{"libraries": [{"server_id", "library_id"}]}` or `{"file_paths": [...]}`. Send neither for every library
Intro & Credits goes to. Optional: `priority` (`1`-`3` or `high`/`normal`/`low`, default `low`), `force`, `library_name`
(job title), `scan_filters` (the [media filters](#per-job-media-filters), libraries only), `redo_older` (`true` redoes
only what an earlier version of this app made).

**Response:** `201` with the created job. `400` for an invalid body (both `libraries` and `file_paths`, a bad `priority`,
invalid `scan_filters`). `503` when the config directory isn't writable.

#### GET /api/markers/servers/{server_id}/status

**Response:** `200` with:

| Field | Meaning |
|---|---|
| `server_id`, `server_type`, `enabled`, `settings` | The server and its stored Intro & Credits block. |
| `capability` | `{state, message, details, warning}`, checked as if Intro & Credits were already on. |
| `can_show` | Marker types this server type can display. |
| `libraries` | Libraries with each one's default selection. |

`capability.state` is one of `ready`, `disabled`, `needs_confirmation`, `needs_plugin`, `plugin_outdated`, `needs_pass`,
`needs_local_db`, `agent_unavailable` (the Plex database node didn't answer, refused the key, is the wrong version or is
beside another Plex), `needs_plex_detection_once`, `unsupported_schema`, `unreachable`, `misconfigured`, or `unknown`
when the check itself failed. `warning` is `""` unless a `ready` Plex couldn't confirm Plex Pass, in which case jobs wait
instead of writing. On Emby, `needs_plugin` carries `details.catalog_listed` (`true`, `false`, or `null` when the catalog
couldn't be read). On a reachable Emby, `details.intro_skip_registered` says whether its Emby Premiere key lets viewers
skip intros (left out when it couldn't be read).

`404` for an unknown server. `500` with a JSON error when the status can't be built. A server turned off on the Servers
page isn't contacted (`capability.state` is `disabled`).

#### GET /api/markers/sources/usage

**Response:** `200` with `{source_id: {day, used, limit, remaining, has_key, low_priority_exhausted, resets_at}}` for
`theintrodb`, `introdb` and `skipdb`, plus `sharing`. `has_key` matters only for `theintrodb`, and the key itself is never returned.
`low_priority_exhausted` is `true` when a full-library (LOW priority) lookup would be refused now: no budget left, or
only the share reserved for higher-priority jobs remains. `resets_at` is when the source's daily limit resets, as an ISO 8601 UTC time, when its last answer said so; otherwise `null`.
`sharing` is `{sent_today, waiting, already_there}`: how many times this app sent to TheIntroDB today (UTC), how many wait to be sent, and how many TheIntroDB already had.

#### GET /api/markers/item

**Query:** either `path` (a file inside a server library), or `server_id` and `item_id`, optionally with `version_file`
(the version's file as a server's search result gave it; needed for Plex, where every version of an item shares its id).

By id, the version opened is the one `version_file` names, else the one whose own id is `item_id` (a Jellyfin version, a
merged Jellyfin item's primary version, or an Emby item), else the item's only version. Another version is never opened
in its place. A Plex `version_file` that names none of the item's versions counts as a version that isn't here. A Plex
item with several versions, asked for without `version_file`, opens the first version whose file is on this disk.

**Response:** `200` with:

| Field | Meaning |
|---|---|
| `known`, `canonical_path`, `duration_ms`, `is_movie` | The file. |
| `use_ours` | `true` when this app's markers are sent to every server for this file. |
| `decisions` | By marker type. |
| `max_credits_sections` | How many credits sections one file can hold. |
| `share_max_ms` | `{type: ms}`: the longest section of each type TheIntroDB takes. |
| `evidence` | Rows, each with a `label`: a chapter's title, season audio's `"10/10"`, or `""`. |
| `servers` | One row per owning server (below). |
| `sharing` | `null` when sharing is off, else `{type: {status, at, detail, resets_at}}`: what happened or will happen to each type's times with TheIntroDB. |

Each `servers` row has `current` (markers as read live), `published` (markers this app wrote), `plan`, `plan_reason`,
`version_count` and, for a server whose state can't be read, `error` (the response still succeeds).

- `plan` is `will_add`, `will_replace`, `will_remove`, `up_to_date`, `waiting`, `keeps_plex` (Plex's own detection replaced
  this app's markers and `on_plex_redetect` is `keep_plex`), `keeps_emby` (the same for Emby), `not_enabled`, `nothing_to_publish` or
  `unknown`.
- `plan_reason` names the types the server keeps, for example "Keeping Plex's credits". On Emby it can also say "Emby skips
  to the end of the file" when decided credits end before the file does.
- `version_count` is a Plex item's number of versions (`Media` entries other than optimized copies), which share one
  marker set. `null` for other servers or when it can't be read.

Errors: `400` when the path isn't a file inside a server library, the query is incomplete, or `item_id` isn't shaped like
an id of that server's type (a Plex rating key is digits only, for example `42`, not `/library/metadata/42`; a Jellyfin or
Emby id is up to 36 ASCII hex digits and dashes starting with a hex digit, or ASCII digits). `404` for an unknown server
or a `server_id` and `item_id` with no file on this app's disk. A version that can't be opened answers `404` with
`"reason": "version_not_here"`; `error` says either "This version isn't on the server any more" or "This version's file
isn't on this disk". Another version is never opened in its place.
`409` when the server is disabled. `500` with a JSON error when the file's data can't be built.

#### POST /api/markers/item/redetect

**Request:** `{"path"}`.

**Response:** `202` with `{"job_id"}`: a HIGH-priority, forced, single-file job. When the file already has a re-detect
pending or running, that job's id is returned instead. `400` when the path isn't a file inside a server library. `503` when
the config directory isn't writable.

#### POST /api/markers/item/use-ours

**Request:** `{"path", "on"}`, `on` being `true` or `false`.

**Response:** turning it on answers `202` with `{"use_ours": true, "job_id"}`. Turning it off answers `200` with
`{"use_ours": false}`, and markers this app already wrote stay until the server detects its own again or a job replaces
them. `400` for a bad body or a path that isn't a file inside a server library. `409` when the file was never checked,
or a job is working on it while turning it on. `503` when the config directory isn't writable.

#### POST /api/markers/item/forget

**Request:** `{"path"}`.

**Response:** `202` with `{"job_id"}`. The file's **use this app's markers** choice is kept. Servers keep showing what
they show until the job finishes. `400`, `409` and `503` as for `use-ours`.

#### POST /api/markers/item/remove-server-markers

**Request:** `{"path", "server_id"}`. Leave `server_id` out to ask every Plex server that has the file. Markers this app
sent stay.

**Response:** `202` with `{"job_id", "results": [{"server_id", "server_name", "removed", "message"}]}`. `job_id` is `null`
when nothing was removed. `400` for a bad body or a path that isn't a file inside a server library. `409` when the file
was never checked, a job is working on it, or every server asked failed (with `results`). `503` when the config directory
isn't writable.

#### POST /api/markers/item/markers

Saves your own markers for one file, locks them and publishes them to every owning server inside the request. Saving is
locking. The save lands before any server is contacted, so a failing server can't lose it.

**Request:** the file as `path` (inside a server library) or `server_id` and `item_id` (and `version_file`, as in
`GET /api/markers/item`), plus `markers`: a non-empty list with one entry per type.

```json
{
  "path": "/media/tv/Show/Season 1/Show - S01E02.mkv",
  "markers": [
    {"type": "intro", "start_ms": 30000, "end_ms": 92000},
    {"type": "credits", "start_ms": 1320000, "end_ms": null}
  ]
}
```

`type` is `intro`, `credits`, `recap` or `preview`. `start_ms` and `end_ms` are whole milliseconds. `end_ms` of `null` or
left out means the marker runs to the end of the file, and an end up to 2 s past the file's length is clamped to it. Two
rules apply to your own marker: it must be inside the file and must end after it starts. The 3 s minimum, the intro length
cap and the position windows that catch a wrong source don't apply.

**Response:** `200` with the file's stored markers and one row per owning server:

```json
{
  "canonical_path": "/media/tv/Show/Season 1/Show - S01E02.mkv",
  "duration_ms": 1440000,
  "markers": {
    "intro": {"type": "intro", "start_ms": 30000, "end_ms": 92000, "locked": true, "locked_at": "2026-09-21T10:15:02+00:00"}
  },
  "servers": [
    {
      "server_id": "plex-default",
      "server_name": "Plex",
      "server_type": "plex",
      "result": "written",
      "message": "…",
      "can_show": ["intro", "credits"],
      "cant_show": [],
      "notes": [],
      "replaced_own": []
    }
  ],
  "queued_job_id": null
}
```

| Field | Meaning |
|---|---|
| `markers` | Every stored marker of the file, keyed by type. |
| `servers[].result` | `written`, `unchanged`, `waiting`, `failed`, `not_enabled` (Intro & Credits is off there) or `nothing_to_publish`. |
| `servers[].message` | The wording a job's row carries. |
| `can_show`, `cant_show` | What that server type can display, and the saved types it can't (Plex and Emby take no recap or preview). |
| `notes` | Per-field notes. On Emby before 4.11.0.14, an edited credits end is published start-only, and the note says so. |
| `replaced_own` | Types whose own markers that server lost to your lock although it is set to keep its own (`keep_plex` or `keep_emby`). |
| `queued_job_id` | The follow-up job's id, or `null` when every server took the save. |

Each call to a server waits at most 8 s. A server the publish hasn't started on 25 s after it began isn't contacted: its
row is `failed` with "Couldn't publish to this server in time; the next Intro & Credits job publishes it". A job already
running on the file gives a `waiting` row: "Intro & Credits is running for this file; the next job publishes your marker".
When any row is `waiting` or `failed`, the save queues that next job: one HIGH-priority, not forced, single-file job
(`source: "inspector"`) that publishes the saved markers and retries a server that hasn't indexed the file yet. A job for
the file that hasn't started yet is reused.

**Errors:** `400` for a body it can't save from (a duplicate type, a marker outside the file or ending before it starts, a
non-integer time), a path outside every server library, or a type no enabled owner can show. `404` for an unknown server
or item. `409` when the server is off, no server with Intro & Credits on has the file (`"reason": "no_marker_owner"`), the
file was never analysed (`"reason": "not_analysed"`) or changed on disk since it was analysed (`"reason": "file_changed"`).
`503` when the config directory isn't writable.

#### DELETE /api/markers/item/markers

Drops your lock on one or more marker types. Nothing is published: the servers keep showing your times until the next run
decides those types again.

**Request:** the file as above, plus `types`: a non-empty list of `intro`, `credits`, `recap`, `preview`.

```json
{"path": "/media/tv/Show/Season 1/Show - S01E02.mkv", "types": ["intro"]}
```

**Response:** `200` with `canonical_path`, `unlocked` (the requested types that were locked), `markers` (the file's
remaining stored markers) and `decisions` for the requested types that have one, for example
`{"intro": {"status": "no_evidence", "reason": "unlocked; the next job decides this type again"}}`. `400`, `404` and `503`
as above. `409` when the server is off or the file was never analysed.

#### GET /api/markers/season

**Query:** `path`, a TV episode file inside a server library (any episode of the season).

Reads this app's own marker data only. No server is contacted.

**Response:** `200` with:

| Field | Meaning |
|---|---|
| `folder`, `show`, `season` | The season folder, and the show and season as the Publish job names them: the show folder's name and `"Season N"` or `"Specials"`. |
| `servers` | The enabled servers holding the episode, in server order: `server_id`, `server_name`, `server_type`, `markers_enabled` (Intro & Credits is on there and this library is selected). |
| `episodes` | The episodes matched as one season (the show's folders for that season on every disk of the library, same season number, at most the 40 nearest in a flat folder, extras left out). |
| `counts` | `episodes` (listed), `total_episodes` (the season's size before the 40-nearest cap) and `ready` (episodes with at least one decided marker, which Publish sends). |

Each episode has `path`, `name`, `episode` (`"E01"`), `known`, `duration_ms`, `intro` and `credits`
(`{status, reason, marker, proposed}` as in `GET /api/markers/item`), `evidence` chips (`[{source, label}]`; only season
audio has a `label`, for example `"10/10"`; markers already on servers are left out) and `servers` dots
(`{server_id: {state, message}}`). `state` is `ok` (last publish wrote this app's markers), `none`, `waiting`, `failed`, `skipped`
or `off` (Intro & Credits is off there, or this episode's library isn't selected or is excluded).

`400` `{"error": "That path isn't a file in any server library."}` (also for a missing `path`) or
`{"error": "Not a TV episode"}` (no `SxxEyy` in the name). `500` `{"error": "Couldn't build the Season view for this file"}`.

#### POST /api/markers/season/publish

**Request:** `{"path"}`, any episode of the season.

**Response:** `202` with `{"job_id"}`: a NORMAL-priority, not forced job named `Intro & Credits: <show> · Season N` (or
`· Specials`) for exactly the episodes `GET /api/markers/season` lists for that path. Decided episodes are sent to every
server that doesn't show them yet. Undecided ones are checked again. While a Publish of the same episodes is pending or
running, its id is returned instead. For example `{"path": "/tv/Show/S01E02.mkv"}` in a flat `Show` folder that also holds
`S02E01.mkv` queues "Intro & Credits: Show · Season 1" for `S01E01.mkv` and `S01E02.mkv` only.

`400` `{"error": "The request body must be a JSON object with a path"}`, `{"error": "That path isn't a file in any server
library."}` or `{"error": "Not a TV episode"}`. `503` when the config directory isn't writable.

#### GET /api/markers/sources/local

**Response:** `200` with `{"season_audio": {"available", "ffmpeg", "message"}, "credits_text": {"available", "message"}}`,
for example `{"season_audio": {"available": true, "ffmpeg": "/usr/lib/jellyfin-ffmpeg/ffmpeg", "message": ""}}`.

- `season_audio.available` needs an ffmpeg with the chromaprint muxer (jellyfin-ffmpeg in the amd64 image; the arm64 image
  has none). `ffmpeg` is the binary found (`null` when none). `message` says why it isn't available (`""` when it is).
- `credits_text.available` is `false` when ONNX Runtime or OpenCV aren't installed or the text detection or recognition
  model is missing or isn't the expected file. arm64 has no GPU path but runs on the CPU. `message` names the reason, for
  example `{"credits_text": {"available": false, "message": "Needs the text detection model, which the Docker image includes; it isn't at /app/models/ch_PP-OCRv4_det_infer.onnx"}}`.
- A check that didn't answer is asked again after 10 minutes.
- A check that fails outright gives `"available": null` for that source only (with `"ffmpeg": null` for season audio and a
  `message` such as "Couldn't check whether credit text can run here"). The other source's answer is unaffected.

#### POST /api/markers/reconcile

**Request:** optional JSON body `{"priority"}` (`1`-`3` or `high`/`normal`/`low`, default `low`). No body is fine.

**Response:**

- `202` `{"job_id": "…", "already_queued": false}` for a new Check servers job, or `{"job_id": "…", "already_queued": true}`
  with the job already pending or running (plus `"paused": true` when that job is paused).
- `200` `{"job_id": null, "reason": "Intro & Credits is off on every server"}`.
- `400` `{"error": "The request body must be JSON"}`, `{"error": "The request body must be a JSON object"}` or
  `{"error": "priority must be 1, 2, 3, high, normal or low"}`.
- `503` when the config directory isn't writable (checked before the body).

---

## Plex loudness

Loudness analysis runs on CPU worker groups (this app's or its nodes') and writes to Plex ([Plex loudness](plex-loudness-normalization.md)).
Plex servers only. Set it up in **Servers → Edit → Processing → Loudness**. It is off until you turn it on per server.

### Per-server settings (`media_servers[].loudness`)

| Key | Type | Notes |
|---|---|---|
| `enabled` | bool | Default `false`. Independent of Intro & Credits and its write confirmation. Needs a [supported Plex](#media-servers) with its database on this machine, or a Plex database node (`markers.plex.agent`, version 1.3.0 or newer) beside a Plex on another machine. Setup Health checks readiness. |
| `library_ids` | array of strings or `null` | Libraries it goes to. `null` = every movie and TV library. An explicit list selects movie and TV libraries only. Photo, Music and other types are refused. |

### Jobs

Loudness jobs have `kind` `loudness` and share the queue, priorities, pause and cancel of other jobs (see
[Jobs endpoints](#jobs-endpoints)). The job's `config` holds `kind`, `source`, `libraries` (`[{"server_id", "library_id"}]`;
empty with no `file_paths` = every library loudness goes to), `file_paths`, and `server_id` when pinned to one server.
A webhook's file joins a waiting webhook loudness job from the same sender with the same pin. Jobs start as soon as a
loudness worker is free (a webhook's after the webhook delay).

File outcomes:

| Outcome | Meaning |
|---|---|
| `loudness_written` | At least one audio track was analysed and stored, or the item was marked analysed. |
| `loudness_up_to_date` | Plex already has loudness for every track and the item is marked analysed, or the file has no audio track. |
| `loudness_no_owners` | No Plex server with loudness on has the file in a chosen library. |
| `loudness_not_in_library` | Plex hasn't added the file yet. A retry job checks it again later, using the global retry count and backoff. The original job row shows the countdown. |
| `loudness_waiting` | Plex's database couldn't be written just then (Plex restarting or busy). The retry job checks again. |
| `loudness_skipped` | Plex lists the file as a trailer or other extra. Plex doesn't take loudness for extras. |
| `skipped_file_not_found` | The file isn't on disk. A webhook's file is checked again by the retry job. |
| `skipped_source_gone` | The file isn't on disk because a newer file replaced it, or an import webhook said it was deleted. No retry. |
| `failed` | A track couldn't be analysed or written (the reason names the track). |
| `partly_failed` | One Plex server has the loudness and another failed. |

### Plex loudness endpoints

| Method | Path | Notes |
|---|---|---|
| `POST` | `/api/loudness/jobs` | Start a job. Body: `libraries` or `file_paths` (inside `MEDIA_ROOT`), `priority` (1-3 or high/normal/low, default low), `library_name`, `scan_filters` (the [media filters](#per-job-media-filters)), `sort_by` (`default`, `newest`, `oldest` or `random`), `redo_older` (redo only files an earlier version of this app wrote). `201` with the job. |

---

## Plex voice activity

Voice activity runs on CPU worker groups (this app's or its nodes') and writes to Plex ([Plex voice activity](plex-subtitle-auto-sync.md)).
Plex servers only. Set it up in **Servers → Edit → Processing → Voice activity**. It is off until you turn it on per server.

### Per-server settings (`media_servers[].voice`)

| Key | Type | Notes |
|---|---|---|
| `enabled` | bool | Default `false`. Needs a [supported Plex](#media-servers) with its database on this machine, or a Plex database node (`markers.plex.agent`, version 1.3.0 or newer) beside a Plex on another machine. Setup Health checks readiness. |
| `library_ids` | array of strings or `null` | Libraries it goes to. `null` = every movie and TV library. An explicit list selects movie and TV libraries only. Photo, Music and other types are refused. |

### Jobs

Voice activity jobs have `kind` `voice` and share the queue, priorities, pause and cancel of other jobs (see
[Jobs endpoints](#jobs-endpoints)). The job's `config` holds the same keys as a loudness job. A file that
already has voice activity is kept.

File outcomes:

| Outcome | Meaning |
|---|---|
| `voice_written` | Voice activity was stored for at least one part of the file. |
| `voice_up_to_date` | Plex already has voice activity for every part, or the file has no audio track. |
| `voice_no_owners` | No Plex server with voice activity on has the file in a chosen library. |
| `voice_not_in_library` | Plex hasn't added the file yet. A retry job checks it again later, using the global retry count and backoff. |
| `voice_waiting` | Plex's database couldn't be written just then (Plex restarting or busy). The retry job checks again. |
| `voice_skipped` | Plex lists the file as a trailer or other extra. |
| `skipped_file_not_found` | The file isn't on disk. A webhook's file is checked again by the retry job. |
| `skipped_source_gone` | The file isn't on disk because a newer file replaced it, or an import webhook said it was deleted. No retry. |
| `failed` | The audio couldn't be analysed or stored (the reason says why). |
| `partly_failed` | One Plex server has the voice activity and another failed. |

### Plex voice activity endpoints

| Method | Path | Notes |
|---|---|---|
| `POST` | `/api/voice/jobs` | Start a job. Body: `libraries` or `file_paths` (inside `MEDIA_ROOT`), `priority` (1-3 or high/normal/low, default low), `library_name`, `scan_filters` (the [media filters](#per-job-media-filters)), `sort_by` (`default`, `newest`, `oldest` or `random`), `redo_older` (redo only files an earlier version of this app wrote). `201` with the job. |

---

## Path mappings

> [!IMPORTANT]
> Add path mappings when your media server sees files at a different path than this container does. Without them the app
> can't find the files and jobs report them as not found. Mappings are per server: each entry in `media_servers[]` has
> its own list.

| Component | Sees the file at |
|-----------|---------------|
| Media server (Plex, Emby, Jellyfin) | `/data/media/Movies/film.mkv` |
| This container | `/media/Movies/film.mkv` |

If the server and this container see the same path (for example both use `/media`), you need no mapping.

### Set up a mapping

Open **Servers**, click **Edit** on the server and add rows on the **Path mappings** tab. Each row has:

| Field | API key | Meaning |
|---|---|---|
| Path on the server | `remote_prefix` | The folder path the media server reports for the file, for example `/data`. |
| Path in this app | `local_prefix` | The folder path this app uses for the same files, for example `/mnt/data`. |
| Path on Apps (Sonarr, Radarr, Webhooks) | `webhook_prefixes` | Only when Sonarr, Radarr or Tdarr use a different path than the media server (for example they use `/data` while Plex uses `/data_disk1`). Leave blank when they match. |

Add one row per root (for example one per disk). **Apply to all servers** replaces every other server's list with this one, after asking. An empty list
clears theirs.

### A server with several roots (for example mergerfs)

When a server has several roots (`/data_disk1`, `/data_disk2`) but Sonarr and Radarr see one path (`/data`), add one row
per server root, each with the same **Path in this app** (`/data`). Enter `/data` in **Path on Apps (Sonarr, Radarr, Webhooks)** on one of the
rows so imports from Sonarr and Radarr still match.

### Examples

| Situation | Path on the server | Path in this app | Path on Apps |
|-----------|----------------|------------------|--------------|
| Different paths in Docker | `/data` | `/mnt/data` | blank |
| Multiple disks, Sonarr sees one path | `/data_disk1` | `/data` | `/data` |
| Same (second disk) | `/data_disk2` | `/data` | blank |

### Find your paths

1. Plex path: Plex Web → Settings → Libraries → Edit → Folders.
2. Emby path: Emby Dashboard → Libraries → Edit → Folders.
3. Jellyfin path: Jellyfin Dashboard → Libraries → Edit → Folders.
4. Container path: your `-v` volume mount.

The saved `path_mappings` on a server entry take precedence over the seed values `PLEX_VIDEOS_PATH_MAPPING` and
`PLEX_LOCAL_VIDEOS_PATH_MAPPING`.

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

A `NODE_ROW` has `id`, `name`, `url`, `enabled`, `state`, `reason`, `version`, `roles`, `legacy`, `platform`, `gpus`,
`cpu`, `busy`, `last_seen`, `checking`, `path_mappings`, `used_by` (`{"groups", "servers"}`), `to_fix`
(`{"must_fix", "recommended"}`) and `edit_tag`. It never holds the key.

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/nodes` | Every `NODE_ROW`, plus `app_version` and `this_app` (this app's `gpus`, `cpu`, `busy`, `used_by`). |
| POST | `/api/nodes/probe` | `{"url", "key"}`, plus `id` to reuse a saved key with `****`. Reports what answers there; saves nothing. |
| POST | `/api/nodes` | Add a node (the [`nodes`](#nodes) fields). `201` with its row. `400` for a bad field, `409` if already added. |
| PUT | `/api/nodes/{id}` | Change `name`, `url`, `key`, `enabled` or `path_mappings`. A new `url` needs the key again. With `edit_tag`, `409` if the node changed since you read it. |
| DELETE | `/api/nodes/{id}` | Remove it. `409` with `used_by` while a worker group or Plex server uses it. |
| POST | `/api/nodes/check` | Check every enabled node in the background. `202`; rows show `checking` until done. |
| POST | `/api/nodes/{id}/check` | Check one node the same way. |
| POST | `/api/nodes/{id}/rescan-gpus` | Detect its GPUs again. Returns the row. `502` if it can't be asked. |
| POST | `/api/nodes/{id}/test-access` | Ask the node to find files from each enabled library, with its saved or posted `path_mappings`. Each library's `outcome` is `ok`, `failed`, `unreadable`, `unmapped`, `empty` or `skipped`. `502` if it can't be asked. |
| GET | `/api/nodes/{id}/suggested-mappings` | Suggested `path_mappings`, one per library folder. |
| GET | `/api/nodes/{id}/health` | Its Setup Health. |
| GET | `/api/nodes/{id}/log` | `{"lines": [{time, level, message}]}`, oldest first. `?lines=` 1-2000, default 200. `502` if it can't be read. |

An unknown `id` is `404`.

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
| POST | `/api/jobs/manual` | **Process a file or folder.** Body `{"file_paths": [...], "force_regenerate", "priority", "server_id", "redo_older"}`; only `file_paths` is required. Paths must be inside `MEDIA_ROOT`; folders expand to their videos. `201` with the job, `400` for a bad path. |
| GET | `/api/media/search` | `?q=` (2 characters or more), optional `?server_id=`. Returns `results`: `kind` (`show`, `movie`, `episode`, `clip`), `title`, `year`, `paths`, `child_count`, `servers`. At most 25. |
| POST | `/api/jobs/{id}/reprocess` | Run a finished job again (`201`). Turns Pause all off; the Pause schedule still applies. A Check servers job answers `202` `{"job_id", "already_queued"}`. `409` while pending or running. |
| POST | `/api/jobs/{id}/fire-webhook-now` | Skip a webhook job's wait. `202`, or `404` when none is waiting. |
| POST | `/api/jobs/chapter-warnings/dismiss` | Hide the chapter-problem banner for current jobs. Returns `{"dismissed": n}`. |
| GET | `/api/jobs/{id}/logs` | `?offset=&limit=` (max 5000) or `?last=N`. |
| GET | `/api/jobs/{id}/files` | Per-file outcomes. `?page=&per_page=` (max 500), `?outcome=`, `?search=`. `?view=requested` lists the selected paths instead. Holds 5000 rows per outcome: past that, `list_truncated` and `truncated_outcomes` are set, and `processed_total` still counts all. |
| POST | `/api/jobs/cancel-bulk` | `{"job_ids": [...]}`, 1 to 500. Returns `cancelled` and `skipped` (`id`, `reason`: `not_found`, `not_active (<status>)`). |
| POST | `/api/jobs/clear` | Delete finished jobs: `{"statuses": [...]}` (default all finished) or `{"job_ids": [...]}`, not both. Returns `cleared`; with `job_ids` also `removed` and `skipped` (`not_found`, `not_finished (<status>)`, `retry_in_progress`). |
| GET | `/api/jobs/stats` | `total`, `pending`, `running`, `completed`, `failed`, `cancelled`. |
| GET | `/api/jobs/workers` | `workers`: type, state, current item, `group_id`, `group_name`, `group_resource`, `retiring`, `job_id`, `current_file`, `job_kind`, `paused`, `node` (`{"id", "name"}` or `null`), `node_state`, `node_cause`. |
| POST | `/api/workers/add` and `/api/workers/remove` | `{"worker_type": "CPU"\|"GPU", "count": N, "group_id", "member_id"}`. Changes a saved group. `409` when more than one group member matches. Busy workers finish their file first. |
| POST | `/api/jobs/{id}/workers/add` and `/api/jobs/{id}/workers/remove` | The same, only while that job runs (`400` otherwise). |

### Library Health

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/library-health` | `servers` (cached results), `servers_configured`, `running`, `last_error`, `next_nightly_at`, `nightly_enabled`, `path_job_limit`. |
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
| POST | `/api/results-versions/{feature}/redo` | Redo only the older results. `202` `{"job_ids"}`. `400` when the feature is off everywhere, `404` for an unknown one. |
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
| GET | `/api/system/config-health` | `config` (whether the folder is writable, and advisories) and `media_mount_issues`. |
| POST | `/api/system/config-health/dismiss` | Hide one advisory for good. `{"kind"}`. |
| POST | `/api/system/rescan-gpus` | Detect GPUs again. `gpus`, `gpu_check_unfinished`, `gpu_check_error`. |
| GET | `/api/system/version` | `current_version`, `latest_version` (may be `null`), `update_available`, `install_type`, `label`, `state` (`update`, `current`, `unreleased`, `unknown`). |
| GET | `/api/system/browse` | Sub-folders of `?path=` (default `/`). `?include_files=1` adds videos, `?show_hidden=1` dot entries. System folders are refused (`403`). |
| GET | `/api/system/notifications` | `notifications`. |
| POST | `/api/system/notifications/{id}/dismiss` | Until the next restart. `400` for an unknown id. |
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
secret. Right ones never count.

These endpoints are limited on every call, per client address:

| Endpoint | Limit |
|----------|-------|
| `POST /api/inspector/status`, `GET /api/inspector/frames` | 120 per minute |
| `POST /api/inspector/show` | 60 per minute |
| `POST /api/inspector/delete-preview` | 30 per minute |
| `GET /api/media/search` | 20 per minute |

---

[Back to Docs](README.md) | [Main README](https://github.com/stevezau/media_preview_generator/blob/dev/README.md)
