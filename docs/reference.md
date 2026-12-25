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
| `width` | Emby, Jellyfin | `320` | Preview image width in pixels. |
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
`media_path`, `plex_videos_path_mapping` and `plex_local_videos_path_mapping` are saved as top-level settings.

| Setting | Settings page | Default | Description |
|---------|---------------|---------|-------------|
| `cpu_threads` | none | `1` | Total CPU workers, 0-64. With worker groups, a post changes the one CPU member; `400` when several groups use CPU workers or the member shares a group. |
| `gpu_threads` | none | `1` | Total GPU workers. Integer. Same rules as `cpu_threads`. |
| `ffmpeg_threads` | none | `2` | CPU threads for each GPU worker's FFmpeg. 0-32, `0` = no cap. The Settings page sets this per GPU in `gpu_config`. |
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
| `MEDIA_ROOT` | `/` | Same as `PLEX_DATA_ROOT`, for media paths (manual jobs, the Inspector, media folder checks). The folder picker still lists other folders. |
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

On the first start these variables are copied into settings.json. After that, settings.json is the source:

- `PLEX_URL`, `PLEX_TOKEN`, `PLEX_CONFIG_FOLDER`, `PLEX_VERIFY_SSL`, `PLEX_TIMEOUT`
- `PLEX_BIF_FRAME_INTERVAL` / `THUMBNAIL_INTERVAL`, `THUMBNAIL_QUALITY`, `TONEMAP_ALGORITHM`, `CPU_THREADS`
- `MEDIA_PATH`, `TMP_FOLDER`, `LOG_LEVEL`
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
  even where the last-quarter-of-the-file rule would refuse them. A movie window above 15 minutes raises the 900 s cap on
  how far before the end a movie's credits may start.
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
or a `server_id` and `item_id` with no file on this app's disk. When the server has the version asked for but its file
isn't on this disk, `404` carries `{"error": "This version's file isn't on this disk", "reason": "version_not_here"}`.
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
| `enabled` | bool | Default `false`. Independent of Intro & Credits and its write confirmation. Needs a [supported Plex](#media-servers) with its database on this machine, or a Plex database node (`markers.plex.agent`, version 1.2.2 or newer) beside a Plex on another machine. Setup Health checks readiness. |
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

Every endpoint needs the access token, except these, which answer without one:

| Endpoint | Purpose |
|---|---|
| `GET /api/health` | Health check. |
| `GET /api/setup/status` | Whether setup is complete. |
| `GET /api/auth/status` | Whether this session is signed in, and the sign-in method. |
| `POST /api/auth/login` | Sign in with `{"token": "..."}`. Limited to 10 per minute. |
| `POST /api/auth/logout` | End this browser's session. |

Webhook receivers (`/api/webhooks/...`) need the webhook secret or the access token instead (see
[Webhook endpoints](#webhook-endpoints)). Until the setup wizard is finished, the setup, settings, Plex sign-in, server,
worker-group, system and log-history routes also answer without a token.

### Authentication

Send the access token in one of these headers:

```bash
# X-Auth-Token header
curl -H "X-Auth-Token: YOUR_TOKEN" http://localhost:8080/api/jobs

# Authorization Bearer header
curl -H "Authorization: Bearer YOUR_TOKEN" http://localhost:8080/api/jobs
```

Find your token in [Access token](getting-started.md#authentication-token), or set a fixed one with `WEB_AUTH_TOKEN`. A
request with a valid token needs nothing else. A wrong or missing token gets `401 {"error": "Authentication required"}`.

A request that relies on the signed-in browser session instead of the token must send the page's CSRF token on every
`POST`, `PUT`, `PATCH` and `DELETE`. The app's pages do this: they carry the token in `<meta name="csrf-token">` and send
it as the `X-CSRFToken` header, and the sign-in form sends it as a hidden `csrf_token` field. A request without it, or with
a stale one, is refused with `400`:

```json
{"error": "This page's security token is missing or out of date. Reload the page and try again. Scripts: send the access token in an Authorization: Bearer or X-Auth-Token header instead."}
```

- `GET` requests never need the CSRF token.
- The webhook receivers (`POST /api/webhooks/radarr`, `/sonarr`, `/sportarr`, `/custom`, `/plex`, `/incoming` and
  `/server/{server_id}`) never need it. They check their own webhook secret.
- The setup wizard sends it too, including before setup is finished.
- With `AUTH_METHOD=external` or `proxy`, browser requests still need it. Scripts send the access token.
- A browser request marked as coming from another origin (`Sec-Fetch-Site` is anything but `same-origin` or `none`) is
  refused even with a valid token. Requests without the header (scripts) rely on the token alone.
- A browser session lasts up to 7 days after its last visit. Signing in starts a new session.
- **Sign out** (`POST /logout`) ends this browser's session. Other browsers stay signed in.
- Changing the access token signs out every browser, however you change it. The browser that sets the token in the setup
  wizard, or restores a full backup, stays signed in.

### Setup & settings endpoints

#### GET /api/setup/status

Whether setup is complete. No token needed.

```json
{
  "configured": true,
  "setup_complete": true,
  "current_step": 0,
  "plex_authenticated": true
}
```

#### Wizard state and completion

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/setup/state` | Wizard state: `{"step": 2, "data": {"server_name": "My Plex Server"}}`. |
| POST | `/api/setup/state` | Save wizard progress. Body `{"step": 2, "data": {...}}`. |
| POST | `/api/setup/complete` | Mark setup complete. Returns `{"success": true, "redirect": "/"}`. |
| POST | `/api/setup/skip` | Skip the wizard. Saves `setup_complete=true` with minimal state. |
| POST | `/api/setup/validate-paths` | Check the wizard's path fields in bulk. |

#### POST /api/setup/preview-file-path

Checks one real file against draft path mappings. It doesn't save the mappings, open file contents, contact a media server
or start work. Available during initial setup. After setup it needs the access token.

**Request:**

```json
{
  "path": "/server/media/Movies/Example.mkv",
  "path_mappings": [
    {"remote_prefix": "/server/media", "local_prefix": "/media", "webhook_prefixes": []}
  ]
}
```

`path_mappings` is optional and defaults to an empty list. `plex_prefix` is accepted as another name for `remote_prefix`. Windows drive and UNC source paths can be mapped to container
paths. The resolved path must stay within `MEDIA_ROOT`, symlinks included.

**Response:** `200` with `input_path`, `local_path`, `mapping_applied`, `exists`, `is_file` and `readable`. A missing file
or folder is a valid result, not an error. `readable` is the container's read-access check. It doesn't validate video
contents, exclusions or library ownership. `400` with `error` for an invalid path or mapping, or a path outside the
permitted root. Limits: 4,096 characters per path, 100 mapping rows, 100 webhook aliases per row, no `..` segments or NUL
characters, 1 MiB request body.

#### GET /api/setup/token-info

Information about the current access token (setup wizard step 5).

```json
{
  "env_controlled": false,
  "token": "****Wx9z",
  "token_length": 43,
  "source": "config",
  "generated": false,
  "auth_method": "internal"
}
```

| Field | Type | Description |
|-------|------|-------------|
| `env_controlled` | boolean | `true` when `WEB_AUTH_TOKEN` sets the token. |
| `token` | string | `****` and the last four characters of the token. `****` alone for a token of four characters or fewer. |
| `token_length` | number | Length of the token. |
| `source` | string | `"environment"` or `"config"`. |
| `generated` | boolean | `true` while the token is the one the app made on first start. Setup then asks for a new one. |
| `auth_method` | string | `"internal"`, `"proxy"` or `"external"` (`AUTH_METHOD`). |

#### POST /api/setup/set-token

Set a custom access token during setup. Body `{"token": "my-custom-password", "confirm_token": "my-custom-password"}`.
Returns `{"success": true}`, or `{"success": false, "error": "..."}` with one of:

- `"Access tokens do not match."`
- `"Token must be at least 8 characters long."`
- `"New token must be different from the current one."`
- `"Token is controlled by WEB_AUTH_TOKEN environment variable and cannot be changed."`

#### GET /api/settings

Current settings. Secrets are masked as `"****"`.

```json
{
  "plex_url": "http://192.168.1.100:32400",
  "plex_token": "****",
  "plex_name": "My Server",
  "plex_verify_ssl": true,
  "plex_config_folder": "/plex",
  "selected_libraries": ["1", "2"],
  "media_path": "/media",
  "path_mappings": [
    {"remote_prefix": "/data", "local_prefix": "/mnt/data", "webhook_prefixes": []}
  ],
  "exclude_paths": [],
  "gpu_config": [
    {"device": "/dev/dri/renderD128", "name": "Intel UHD 630", "type": "intel", "enabled": true, "workers": 4, "ffmpeg_threads": 2}
  ],
  "cpu_threads": 2,
  "worker_groups": [],
  "worker_groups_revision": 0,
  "scan_workers": 0,
  "thumbnail_interval": 10,
  "thumbnail_quality": 4,
  "tonemap_algorithm": "hable",
  "routing_rules": {"dolby_vision": true, "hdr": false},
  "log_level": "INFO",
  "log_rotation_size": "10 MB",
  "log_retention_count": 5,
  "job_history_days": 30,
  "webhook_enabled": true,
  "webhook_delay": 60,
  "webhook_retry_count": 5,
  "webhook_retry_delay": 30,
  "webhook_secret": "****",
  "auto_requeue_on_restart": true,
  "requeue_max_age_minutes": 720,
  "incoming_job_priority": 1,
  "loudness_nice_level": 10,
  "config_backup_keep": 10,
  "config_backup_max_age_days": 0,
  "frame_reuse": {"enabled": true, "ttl_minutes": 60, "max_cache_disk_mb": 2048},
  "markers": {"detect": {"intro": true, "credits": true, "recap": false}}
}
```

`plex_url`, `plex_token`, `plex_verify_ssl`, `plex_config_folder`, `selected_libraries`, `path_mappings` and
`exclude_paths` come from the first Plex server. The response also includes `plex_videos_path_mapping`,
`plex_local_videos_path_mapping`, `gpu_threads` and `ffmpeg_threads`. `incoming_job_priority`
is `1` (high), `2` (normal) or `3` (low). `path_mappings[].remote_prefix` is the key for Plex, Emby and Jellyfin.

On a worker group with exactly one member, `worker_groups` also shows that member's `resource`, `device`, `count` and
`job_types` at the group level (read-only).

#### POST /api/settings

Update settings. Send only the fields to change. Returns `{"success": true}` (plus a `warning` when no workers are
configured). A bad value returns `400` with `error` and saves nothing. The accepted keys are in
[Other processing settings](#other-processing-settings).

```json
{
  "gpu_config": [{"device": "/dev/dri/renderD128", "ffmpeg_threads": 2}],
  "thumbnail_interval": 10,
  "plex_url": "http://192.168.1.100:32400"
}
```

- Use the [worker-groups API](#worker-group-endpoints) for worker allocation. `cpu_threads`, `gpu_threads` and the
  `enabled` and `workers` fields of `gpu_config` change the one matching worker group member. They are refused with `400`
  when several groups use that resource, or when the device's group has several members (change it under Workers).
- `gpu_config` entries with only tuning fields (`ffmpeg_threads`) merge into the stored device settings.
- Zero workers make jobs wait until a worker is enabled. Saving worker counts never clears Pause all or the pause
  schedule.
- `selected_libraries` turns previews on for the libraries it lists on the first Plex server and off for its others. List
  each by its id, or as an object with the `id`, `name` and `type` that `GET /api/plex/libraries` returns. A Photo
  library that isn't saved yet needs its `type`: listed by id alone, it stays off.
- `markers` (the Intro & Credits block) may be partial. Posted keys merge over the stored block: `detect` key by key,
  `sources` by `id` (a list naming every source sets their order, a shorter one updates those sources where they are, and
  naming a source twice is a `400`). `api_key: "****"` keeps the stored TheIntroDB key and `""` clears it.

### Plex sign-in endpoints

| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/plex/auth/pin` | Create a Plex sign-in PIN. Returns `{"id": 12345, "code": "ABCD1234", "auth_url": "https://app.plex.tv/auth#?clientID=...&code=ABCD1234"}`. |
| POST | `/api/plex/auth/pin/{id}` | Whether the PIN was approved: `{"authenticated": true, "auth_token": "..."}` or `{"authenticated": false, "auth_token": null}`. Until setup is finished, an approved token is also saved. |
| GET | `/api/plex/servers` | The user's Plex servers (below). |
| GET, POST | `/api/plex/libraries` | Libraries from a Plex server (below). |
| POST | `/api/plex/test` | Test a Plex connection. Body `{"url": "...", "token": "..."}`. Returns `{"success": true, "server_name": "...", "error": null}` or `{"success": false, "error": "..."}`. |

`GET /api/plex/servers`:

```json
{
  "servers": [
    {
      "name": "My Server",
      "machine_id": "abc123",
      "host": "192.168.1.100",
      "port": 32400,
      "ssl": false,
      "uri": "http://192.168.1.100:32400",
      "owned": true,
      "local": true,
      "connections": [{"uri": "http://192.168.1.100:32400", "address": "192.168.1.100", "port": 32400, "protocol": "http", "ssl": false, "local": true, "relay": false}]
    }
  ]
}
```

`/api/plex/libraries` takes optional `url`, `token` and `verify_ssl`, which default to the saved Plex values. Send a
token with `POST`, in a JSON body, so it stays out of URLs and access logs. `GET` takes the same three as query
parameters. `400` when no URL or token is available.

```json
{
  "libraries": [
    { "id": "1", "name": "Movies", "type": "movie" },
    { "id": "2", "name": "TV Shows", "type": "show" }
  ]
}
```

### Worker group endpoints

All use the normal session or access token authentication and are also available during initial setup.

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/worker-groups` | Saved groups, `revision`, app `timezone`, `limits`, detected `hardware`, `nodes` (each added node's id, name, state and reason, with its GPUs and CPU cores, for the device picker; never its address or key), current `capacity`, `warnings` and Pause all state. |
| PUT | `/api/worker-groups` | Replace the complete group list with `{"groups":[...],"revision":N}`. `400` for an invalid configuration. `409` when another change advanced the revision: reload and reconcile before resubmitting. |
| POST | `/api/worker-groups/{id}/scale` | Change a saved count: exactly `{"delta":1}`, `{"delta":-1}` or `{"enabled":true/false}`. `delta` works on single-member groups. On a group with several members it returns `409` (use the member route). `404` for an unknown group, `400` for an invalid action or capacity limit. |
| POST | `/api/worker-groups/{id}/members/{member_id}/scale` | Add or remove one worker on one device: exactly `{"delta":1}` or `{"delta":-1}`. `404` for an unknown group or member, `409` when the group is disabled, `400` outside 1-64 workers or past a capacity limit. |

A group sent without `members` but with `resource`, `device`, `count` and `job_types` is read as one member. When `members` is also sent, a group-level field that disagrees with the only member is refused with `400`.

For example, after loading revision 3, replace the configuration with one group that runs previews on a GPU and loudness
on the CPU overnight:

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

A `PUT` replaces all groups, so include every group you want to keep. Use scale for a single immediate count or Enabled
change. A decrease to zero disables the group and keeps its saved positive count. An Enabled action restores that count.
A successful change returns the updated `GET` snapshot plus `success: true`. An optional `warning` means the settings were
saved but live reconciliation failed. Check the logs.

`capacity.groups` rows have `id`, `name`, `desired`, `target`, `available`, `busy`, `finishing`, `state`,
`next_available_at` (ISO timestamp or `null`) and `members` (one row per device with `id`, `resource`, `device`, the same
counts and `state`).

- `desired` is the enabled saved count. `target` reflects current hours and hardware.
- `busy` excludes retiring work, which counts as `finishing`. `available` is zero during Pause all.
- `state` is `active`, `disabled`, `off_hours`, `hardware_unavailable` or `draining`. Removed groups can stay in the
  snapshot while their files finish.
- `capacity.current` sums current targets by CPU and GPU. `capacity.peak` gives the configured weekly peaks. Neither is a
  CPU utilization percentage.
- `warnings` report unavailable hardware (`code: "hardware_unavailable"`) and job types with no compatible hours outside
  the pause schedule (`code: "no_eligible_workers"`).
- `processing_paused` and `pause_reasons` describe Pause all and the pause schedule (see
  [Processing state](#processing-state-pause-all)).

### Nodes endpoints

Access token or session, like every other route. A `NODE_ROW` is a node's `id`, `name`, `url`, `enabled`, `state` and
plain `reason`, `version`, `roles`, `legacy` (a Plex database node that only answers `/v1/ping`), `platform`, `gpus`,
`cpu`, `busy`, `last_seen`, `checking` (a check is running or queued), `path_mappings`, `used_by`
(`{"groups": [...], "servers": [...]}`), `to_fix` (`{"must_fix": n, "recommended": n}`, its Setup Health counts) and
`edit_tag`. It never holds the key.

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/nodes` | Every node as a `NODE_ROW`, this app's `app_version`, and `this_app`: this app's own machine (not a node), as `gpus`, `cpu` (`cores`), `busy` and `used_by` (`{"groups": [...]}`, the groups with a member on this app). |
| POST | `/api/nodes/probe` | `{"url", "key"}` (and `id` to reuse a saved node's key with `****`): what answers there. Nothing is saved. |
| POST | `/api/nodes` | Add a node (the [`nodes`](#nodes) fields). `201` with its row. `400` for an invalid field. `409` when the machine answering there is already added. |
| PUT | `/api/nodes/{id}` | Change `name`, `url`, `key`, `enabled` or `path_mappings`. A new `url` needs the key typed again. With the row's `edit_tag`, `409` when the node was saved from somewhere else since that row was read. |
| DELETE | `/api/nodes/{id}` | Remove it. `409` with `used_by` while a worker group member or a Plex server uses it. |
| POST | `/api/nodes/check` | Check every node that is on, in the background. `202` at once. Each row's `checking` is `true` until its check ends. |
| POST | `/api/nodes/{id}/check` | Check it in the background. `202` at once. Its row's `checking` is `true` until the check ends. |
| POST | `/api/nodes/{id}/rescan-gpus` | Ask it to detect its GPUs again. Answers with the fresh row. |
| POST | `/api/nodes/{id}/test-access` | Sample every enabled library and ask the node to find each file, with its saved `path_mappings` or posted ones. Each library has an `outcome`: `ok`, `failed`, `unreadable`, `unmapped`, `empty` or `skipped`. |
| GET | `/api/nodes/{id}/suggested-mappings` | Rows to pre-fill for a node with none saved: one per library folder, the same path on the node. |
| GET | `/api/nodes/{id}/health` | Its Setup Health. |
| GET | `/api/nodes/{id}/log` | Its last `lines` (1-2000, default 200) log lines, oldest first, as `{time, level, message}`. |

An unknown `id` is `404`.

### Processing state (Pause all)

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/processing/state` | Pause state: `paused` and `reasons`, for example `{"paused":true,"reasons":["manual","quiet_hours"]}`. Pause all survives restarts. |
| POST | `/api/processing/pause` | Turn Pause all on: pauses active processing and new starts. Returns `{"paused":true}`. |
| POST | `/api/processing/resume` | Turn Pause all off. The pause schedule can still hold processing. Returns the effective `paused` state and its `reasons`. |

Worker availability never clears these holds.

### Jobs endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/jobs` | List jobs (filtered, paged). |
| POST | `/api/jobs` | Create a library job. |
| GET | `/api/jobs/{id}` | Job details. `404` for an unknown id. |
| GET | `/api/jobs/{id}/attempts` | Attempts of a retrying job. |
| GET | `/api/jobs/{id}/file-list` | The job's first files, for its row on the Dashboard (`?limit=`, default 10, max 50): `{"files": [{"title", "name", "path"}], "total": N}`. The files it was given come first, then the files it has run. `404` for an unknown id. |
| POST | `/api/jobs/{id}/cancel` | Cancel the job. |
| POST | `/api/jobs/{id}/pause` | Pause this pending or running job, for all job kinds. Returns the job. `409` for a finished job, `404` for an unknown id. Doesn't change Pause all. |
| POST | `/api/jobs/{id}/resume` | Remove this job's own pause. Returns the job plus `processing_paused`. A pause schedule can keep `paused` true. `409` for a finished job, and for a job paused only by the stop time of a schedule that will still resume it. `404` for an unknown id. |
| POST | `/api/jobs/{id}/priority` | Change the priority. Body `{"priority": "high"\|"normal"\|"low"}` or `1`\|`2`\|`3`. Returns the job. An unrecognised value becomes Normal. |
| POST | `/api/jobs/{id}/retry-now` | Skip the countdown to the next retry attempt of a job that is retrying. Returns `{"fired": true, "job_id", "retry_job_id"}`. `404` for an unknown job, `400` when the job isn't retrying, `409` when no retry is waiting. |
| DELETE | `/api/jobs/{id}` | Delete a finished job. `404` for an unknown or running job. |

Priority `1` is high, `2` normal, `3` low. Jobs wait by priority, then by creation time. A job's `priority` field holds the
number.

#### GET /api/jobs

Optional query parameters:

| Parameter | Meaning |
|---|---|
| `page` | Default `1`. `0` returns all jobs. |
| `per_page` | Default `50`, maximum `200`. |
| `status` | `active`, `running`, `pending`, `completed`, `failed`, `cancelled`, `paused` or `chapter_warnings`. Omit or use `all` for every status. Anything else returns `400`. See the notes below. |
| `q` | Case-insensitive search of job, library, source and server labels. |
| `kind` | `previews`, `intro_credits`, `loudness` or `voice`. Anything else returns `400`. |
| `server_id` | Jobs that started on, publish to, or touch libraries of that server. |
| `library_server_id` and `library_id` | An exact server and library pair. Send both or neither. |
| `include_retry_attempts` | `1` includes the hidden per-attempt retry jobs. |

- `active` is unfinished pending or running jobs, including paused jobs and jobs that are retrying. The Dashboard starts here.
- `paused` is pending or running jobs with their own pause, whatever Pause all says.
- `chapter_warnings` is visible finished preview jobs whose saved publisher summaries report failed, waiting or incomplete
  chapters.

Filters apply before paging. Running jobs come first, then pending jobs by priority and creation time, then finished jobs,
newest first. A retry chain shows as one row unless `include_retry_attempts` is `1`.

The response has `jobs`, `total`, `page`, `per_page`, `pages`, `filter_options` (the `servers` and `libraries` you can
filter by) and `chapter_warning_count`: the number of visible finished preview jobs with saved chapter issues, across all
filters. Each job in the list also carries `library_names` (empty when it names none) and `library_scope`.

Every job object has these fields:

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
  "publishers": [],
  "progress": {
    "percent": 45.0,
    "current_item": "Movie Title",
    "total_items": 100,
    "processed_items": 45,
    "current_file": "/media/movies/Movie Title.mkv",
    "current_files": ["/media/movies/Movie Title.mkv"],
    "outcome": {"generated": 40, "skipped_bif_exists": 5},
    "retry_eta": null,
    "retry_wait_total": null,
    "marker_sources": null,
    "cpu_fallback_files": 0
  },
  "error": null,
  "config": {}
}
```

`status` is `pending`, `running`, `completed`, `failed` or `cancelled`. `publishers` has one row per server the job
published to (`server_id`, `server_name`, `server_type`, `adapter_name`, `status`, `message`, `canonical_path`).
`GET /api/jobs/workers` lists what each worker is on.

#### POST /api/jobs

**Request:** `{"library_id": "1", "library_name": "Movies"}`

Other accepted fields:

- `library_ids` and `library_names` (lists, for several libraries).
- `libraries`: a list of `{"server_id", "library_id"}` pairs, which keeps the same library id on two servers distinct.
  Pairs on several servers make one job: each file is processed once and published to every server that owns it.
- `server_id`. Without it, the app infers the server when every chosen library belongs to one server, and the job
  publishes only there.
- `priority`: `high`, `normal`, `low` or `1`-`3`. Default normal.
- `config`: may set `force_generate`, `regenerate_thumbnails`, `sort_by`, `selected_libraries`, `selected_library_ids`,
  `redo_older` (a list of `previews` and `chapter_thumbnails`: redo only what an earlier version of this app made) and
  the [media filters](#per-job-media-filters). Other keys are dropped with a warning and aren't saved with the job.

**Response:** `201` with the created job object (the shape of `GET /api/jobs/{id}`). `400` for an invalid filter or a
library name that no server the job runs on has, before a job is created. `503` when the config folder isn't writable.

For example, process movies added in the last 30 days and released in 2020 or later:

```json
{
  "library_id": "1",
  "library_name": "Movies",
  "config": {
    "sort_by": "newest",
    "added_filter": "last_days",
    "added_last_days": 30,
    "movie_year_from": 2020
  }
}
```

For TV libraries, `"latest_seasons": 2` selects the most recent two available seasons per show. In mixed selections,
movie-year filters affect only movies and season filters only episodes. Added-date filters apply to both.

#### GET /api/jobs/{id}/attempts

For a job that is retrying. Returns `{"chain_id", "attempts": [...], "max_attempts"}`. The first attempt is the
original job (`retry_attempt: 0`, `is_originating: true`), followed by each retry job in order. `404` when the job has no
retries.

### Schedules endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/schedules` | List schedules: `{"schedules": [...], "load_status": {...}}`. |
| GET | `/api/schedules/{id}` | One schedule. `404` for an unknown id. |
| POST | `/api/schedules` | Create a schedule (`201`). |
| PUT | `/api/schedules/{id}` | Update a schedule. |
| DELETE | `/api/schedules/{id}` | Delete a schedule. |
| POST | `/api/schedules/{id}/run` | Run now. Returns `{"success": true, "paused": false}`. `paused` is `true` when processing is paused and the job waits for it to resume. |
| POST | `/api/schedules/{id}/enable` and `/api/schedules/{id}/disable` | Turn a schedule on or off without deleting it. Returns the schedule. |
| GET | `/api/schedules/builtin` | The built-in daily jobs: `{"jobs": [...]}` with `library_health` (`enabled`, `time`, `catch_up`, `catch_up_max_files` (500), `next_run`) and `check_servers` (`enabled`, `time`, `intro_credits_on`, `next_run`). |
| PUT | `/api/schedules/builtin/{id}` | Change a built-in job. Send only the fields to change: `time` (`HH:MM`) and `enabled`, and for `library_health` also `catch_up`. Returns the job. `400` for a bad value or a field the job doesn't have, `404` for an unknown id. |
| POST | `/api/schedules/builtin/{id}/run` | Run a built-in job now. Returns `{"ok": true}`. For `check_servers` it also returns `job_id` and `reused` (`true` when a job was already there). `409` when a Library Health check is already running, or when Intro & Credits is off on every server. |
| POST | `/api/schedules/recover_from_backup` | Restore `schedules.json` from its newest backup after it failed to load. `200` with `{"status": "ok"}`, otherwise `409` with `status` (`no_backup` or `write_failed`) and `error`, which says what went wrong and how to fix it. |

#### POST /api/schedules

Fields:

| Field | Meaning |
|---|---|
| `name` | Required. |
| `cron_expression` or `interval_minutes` | One is required. |
| `library_id` or `library_ids`, `library_name` | The libraries. `library_id: null` on a Recently added schedule uses the libraries selected in Settings. |
| `server_id` | Pins the schedule to one server. `""` on a `PUT` clears the pin. |
| `enabled` | Default `true`. |
| `priority` | See below. |
| `stop_time` | `HH:MM`, container-local time. Pauses the schedule's job, and any retry of it, at that time. The next start resumes them. |
| `config` | See below. |

`400` for an invalid value. `503` with `config_health` when the config folder isn't writable.

Cron, full library:

```json
{
  "name": "Nightly Movies",
  "library_id": "1",
  "cron_expression": "0 2 * * *"
}
```

Interval, full library:

```json
{
  "name": "Every 4 Hours",
  "library_id": "1",
  "interval_minutes": 240
}
```

Recently added scan:

```json
{
  "name": "Recently Added Scanner",
  "library_id": null,
  "interval_minutes": 15,
  "enabled": true,
  "config": {
    "job_type": "recently_added",
    "lookback_hours": 1
  }
}
```

`priority` is `1`, `2` or `3`:

| Request | Result |
|---|---|
| `priority` omitted on `POST` | Unpinned. A `recently_added` schedule follows `incoming_job_priority` (High by default). A `full_library` schedule runs at Normal. |
| `priority` omitted on `PUT` | An existing pin is kept. |
| `priority: null` on `PUT` | The pin is cleared. |

`config.job_kinds` is a non-empty list of `"previews"`, `"intro_credits"`, `"loudness"` and `"voice"` (returned in that order). Every
kind listed runs each time the schedule starts. An unknown kind or an empty list returns `400`. When it is omitted, a
`recently_added` schedule runs all four kinds and any other schedule runs `["previews"]`.

`config.job_type` says which files the kinds run on:

- `"full_library"` (default): the whole library.
  - Each kind starts as its own job in the schedule's libraries (`library_ids`). A kind that fails to start doesn't stop
    the others.
  - Previews processes the items missing previews.
  - The config accepts the [media filters](#per-job-media-filters), which apply to every kind.
  - `priority` applies to every kind. Unpinned, Previews follows its usual default and Intro & Credits, loudness and voice activity run
    at Low.
  - `config.libraries` (optional) is a list of `{"server_id", "library_id"}` objects, the exact libraries picked (**Start
    new job** sends the same pairs). An invalid list returns `400`. Without it, `library_ids` plus `server_id` apply.
  - Picks on several servers create one job per kind over all the pairs, and a file the servers share is processed once.
  - A kind is skipped while an earlier job of the same kind from the schedule is still pending or running.
- `"recently_added"`: one Recently added scan instead. Needs `config.lookback_hours` (float, clamped to 0.25-720).
  - It scans items added within the lookback window (Plex `addedAt`, Emby and Jellyfin `DateCreated`), counted back from
    when the job was created. A job that waited for a slot, or restarted, still covers that window.
  - Previews are generated only when `"previews"` is in `job_kinds`. The other kinds run as follow-up jobs for the files
    found. With Previews off, the scan only lists the files and creates the follow-up jobs. Nothing found, nothing created.
  - The scan is one preview job with a Files-panel row per file, with the usual retry for files a server hasn't indexed
    yet.
  - When `library_id` is `null`, it scans the libraries selected in Settings (or every supported library when none are
    selected). When set, only that library is scanned.
  - Works for Plex, Emby and Jellyfin.

When a schedule starts (or `POST /api/schedules/{id}/run` is called), it first resumes every job its stop time paused
and that its kinds still cover (a Recently added schedule always covers its scan job), and creates no jobs that time.
When it resumes only retries, it also starts what is due.

A stop time pauses the schedule's jobs even when a job is already paused by hand. A resume by hand removes only the
pause by hand while the schedule will still resume the job. Once the schedule is deleted, turned off, or changed so that
a start no longer resumes the job, a resume by hand removes the stop time's pause too. Each of those three changes
leaves the job paused and logs a warning naming it. A paused retry has no row of its own, so it resumes at once.

Schedule starts during Pause all or the pause schedule are skipped, not saved for a catch-up run. Repeated starts for an
unchanged scope can reuse a pending request that hasn't started, and a Recently added scan can widen its pending lookback.
Jobs that already started aren't expanded by later starts. Worker availability doesn't create jobs and doesn't change
start and stop times.

### System endpoints

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| GET | `/api/health` | No | Health check. |
| GET | `/api/system/status` | Yes | `gpus`, `gpu_check_unfinished` (why the GPUs aren't known yet, empty otherwise), `gpu_check_error` (why the last check failed, empty otherwise), `running_job` and `pending_jobs`. |
| GET | `/api/system/config` | Yes | Current configuration. |
| GET | `/api/libraries` | Yes | Libraries across every enabled server, each tagged with `server_id`, `server_name` and `server_type`. `type` is `movie`, `show`, `photo` or empty; `display_type` names the library's kind (for example `sports` or `home_videos`). `scan_note` says why a scan finds nothing in an Emby or Jellyfin home video, music video or photo library (empty for every other library). `?server_id=` limits it to one server. `?url=&token=&verify_ssl=` lists a Plex server that isn't saved yet (the saved token is only sent to the saved address). A server that can't be listed is named in `errors` (`server_id`, `server_name`, `error`) beside the other servers' libraries; with `?server_id=` the answer is `502` with `error`. |

### Multi-media-server endpoints

Per-server details are in [Multi-server](multi-server.md).

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/servers` | List configured servers (auth redacted). |
| POST | `/api/servers` | Add a server. This app generates its id. |
| GET | `/api/servers/{id}` | One server (auth redacted). `library_notes` maps the id of each library a scan can't list to the reason (`GET /api/servers` has it too). |
| PUT, PATCH | `/api/servers/{id}` | Update. Redacted auth values are kept. A body without `markers` keeps the stored Intro & Credits block. A partial `markers` merges over it, `plex` and `emby` sub-blocks included (a key sent as `null` wins). `"markers": null` resets the block to the defaults, with Intro & Credits off. |
| DELETE | `/api/servers/{id}` | Remove a server. |
| POST | `/api/servers/test-connection` | Test a candidate config without saving. |
| POST | `/api/servers/{id}/refresh-libraries` | Fetch the server's library list again. |
| GET | `/api/servers/owners?path=...` | Which servers own a path. |
| GET | `/api/servers/{id}/output-status?path=...&item_id=...` | Whether publisher output files exist for a path on this server. Plex works out its bundle destination from the readable local source file, so it needs neither `item_id` nor a live connection. Emby also derives its path locally. Jellyfin off-media output needs `item_id`. |
| POST | `/api/servers/auth/emby/password` | Exchange a user name and password for an Emby token. |
| POST | `/api/servers/auth/jellyfin/password` | Exchange a user name and password for a Jellyfin token. |
| POST | `/api/servers/auth/jellyfin/quick-connect/initiate` | Begin Quick Connect. |
| POST | `/api/servers/auth/jellyfin/quick-connect/poll` | Poll for approval. |
| POST | `/api/servers/auth/jellyfin/quick-connect/exchange` | Exchange the approved secret for a token. |
| GET | `/api/servers/{id}/health-check` | Per-server settings audit. Returns `{vendor, issues, issue_count, fixable_count}`. Each `issues[]` entry has `{flag, label, severity, current, recommended, rationale, library_id, library_name, fixable}`. Plex reads server-wide preferences (`/:/prefs`). Emby and Jellyfin read per-library `LibraryOptions`. Answers 502 `{error}` when the server's settings can't be read. |
| POST | `/api/servers/{id}/health-check/apply` | Apply settings. `{}` fixes every issue at the recommended value. `{"flags": ["FlagName", ...]}` fixes only the named flags. `{"set": [{"flag": "X", "value": true\|false, "library_ids": ["id"]\|null}]}` sets each flag to the explicit value. `value` must be a JSON `true` or `false`, and `flag` a setting this app offers for that server type, else `400`. Returns `{ok, results}` keyed `<library_id>:<flag>` (`:<flag>` for server-wide preferences). |
| GET | `/api/servers/{id}/previews-readiness` | Readiness payload for every server type (below). Drives the Setup Health card. See the [Setup Health guide](guides/previews-readiness.md). |
| POST | `/api/servers/{id}/install-plugin` | Jellyfin and Emby (`400` for Plex). Jellyfin: adds the Media Preview Bridge manifest URL to Jellyfin's plugin repositories, queues the package install and restarts Jellyfin. Returns `{ok, steps: [{step, ok, detail}], error}`. Emby: installs Media Preview Bridge for Emby from Emby's plugin catalog and restarts Emby. When the catalog doesn't list it, answers `ok: false, manual: true` (install the DLL by hand). Returns `{ok, steps, error, manual}`. |
| POST | `/api/servers/{id}/uninstall-plugin` | Jellyfin only (`400` otherwise). Removes the Media Preview Bridge plugin (`404` from Jellyfin counts as already gone) and restarts Jellyfin. The repository URL stays. Same response shape as `/install-plugin`. |
| POST | `/api/servers/{id}/plex-library-markers` | Plex only. Setup Health's **Turn on** for a library whose own *Intro markers* or *Credits markers* setting is off (Plex then hides every marker of that type there, this app's included). Body `{"library_id": "2", "prefs": ["enableIntroMarkerGeneration", "enableCreditsMarkerGeneration"]}` (one or both). Sets them on for that library only. `400` for any other pref, a library outside the server's Intro & Credits selection, or a non-Plex server. Returns `{ok, library_id, prefs}` or `{ok: false, error}`. |
| POST | `/api/servers/{id}/plex-marker-detection` | Plex only. Setup Health's **Set server-wide to Never**. Body `{"types": ["intro", "credits"]}` (one or both). Stops Plex's own detection for those types without hiding any marker. `400` for any other type, a non-Plex server, or a server with Intro & Credits off. Returns `{ok, types}` or `{ok: false, error}`. |
| POST | `/api/servers/{id}/plex-scheduled-jobs` | Plex only. Setup Health's fix that sets Plex's scheduled jobs so new previews show without waiting for its maintenance window. The values come from Plex's current settings, not the request. Body `{}`. Returns `{ok, error}`. `409` when no Plex job is waiting on a maintenance window. `404` for an unknown server, `400` for a non-Plex server. |
| POST | `/api/servers/{id}/plex-loudness-analysis` | Plex only. The recommended **Set to Never** fix, with a confirmation dialog in Setup Health. Body `{}`. Affects Plex's native analysis in every library, including music. Existing measurements are kept. Needs the loudness switch on, eligible selected video libraries, CPU loudness hours outside the pause schedule and a fresh successful writer-readiness check. `409` when the server is disabled, the selection is empty, no eligible CPU hours exist or the writer is unavailable. `400` for a non-Plex server or loudness off. `404` for an unknown server. Check `ok` in the response even on `200`, because Plex can refuse the update. |
| POST | `/api/servers/{id}/plex-voice-activity` | Plex only. The **Set to Never** fix on the Plex voice activity row. Body `{}`. Sets Plex's server-wide **Generate voice activity data** to Never. Needs voice activity on, selected video libraries, CPU voice activity hours outside the pause schedule and a fresh successful check that this app can store voice activity. `409` when the server is disabled, the selection is empty, no eligible CPU hours exist or this app can't store voice activity. `400` for a non-Plex server or voice activity off. `404` for an unknown server. Check `ok` in the response even on `200`, because Plex can refuse the update. |
| POST | `/api/servers/{id}/plex-voice-library-activity` | Plex only. The **Turn off in this app's libraries** fix on the same row. Body `{"library_ids": ["1"]}`, each one of this app's voice activity libraries. Same checks and statuses as `plex-voice-activity`; `400` also for ids outside this app's libraries. |
| POST | `/api/servers/{id}/plex-loudness-library-analysis` | Plex only. Setup Health's **Turn off in this app's libraries** fix, offered when Plex has libraries this app doesn't measure. Body `{library_ids: [...]}`, each one of this app's selected loudness libraries. Same requirements and status codes as the row above, plus `400` when `library_ids` is empty or names a library outside the selection. Music and other libraries keep Plex's own analysis. |
| POST | `/api/servers/{id}/previews-readiness/dismiss` and `/undismiss` | Hide or show again one recommended Setup Health check. Body `{"check_id": "..."}`. Stored in the server's `health_dismissals`. |
| GET | `/api/bif/servers/{id}/search?q=<query>` | One server's preview search. Returns up to 15 results, each `{title, type, year, media_file, preview_path, preview_kind, preview_exists}`. `preview_kind` is `bif` (Plex, Emby) or `trickplay` (Jellyfin). Limited to 10 per minute. The Inspector searches every server through `GET /api/media/search`. |
| GET | `/api/bif/trickplay/info?server_id=...&path=...` | Sheet metadata for a Jellyfin trickplay folder. `path` is the folder of sheets, the `preview_path` a server search returns: `<video name>.trickplay/<width> - <columns>x<rows>` next to the video, or the item's folder in Jellyfin's config folder. |
| GET | `/api/bif/trickplay/frame?server_id=...&sheets_dir=...&index=N&tile_width=10&tile_height=10` | One thumbnail JPEG sliced from a trickplay tile sheet. |

Sign-in flows for scripts. Emby: `POST /api/servers/auth/emby/password` with `{"url","username","password"}` returns `{"access_token","user_id","server_id"}`. Put those into the `auth` block of `POST /api/servers` with `method` `password`, or skip the call and use `{"method": "api_key", "api_key": "..."}`. Jellyfin password works the same way at `/api/servers/auth/jellyfin/password`. Jellyfin Quick Connect (an admin must turn it on): `initiate` with `{"url"}` returns `{"code","secret"}`. Show the code to the user. `poll` with `{"url","secret"}` returns `{"authenticated": false}` until approved, then `true`. `exchange` with `{"url","secret"}` returns `{"access_token","user_id",...}`. Save with `auth.method` `quick_connect`.

`GET /api/servers/{id}/previews-readiness` returns
`{vendor, overall_ok, sections: [{id, title, ok, severity, checks: [{id, label, tooltip, ok, severity, current, recommended, actions: {enable?, disable?}, reason, meta}]}]}`.
A check can be marked `informational: true`. It stays visible when its severity is `info` without becoming a
recommendation or making its section unhealthy. A check can carry an `optional_action` (the name of an entry in `actions`)
and an `optional_label` for its button.
A check that fails to run answers `502`.

### Inspector endpoints

The Inspector page (`/inspector`, [guide](guides.md#inspector)) searches with `GET /api/media/search`, reads a file's
Intro & Credits with `GET /api/markers/item`, and draws preview thumbnails with `GET /api/bif/frame` and
`GET /api/bif/trickplay/frame`. These routes add what it needs. All take the access token or a signed-in session (`POST`
routes also the CSRF token from a browser).

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/inspector/status` | Preview and Intro & Credits state for search rows. |
| POST | `/api/inspector/show` | A show's seasons and episodes, each with its Intro & Credits state. |
| GET | `/api/inspector/file?path=...` | Where each server keeps one file's preview, its Plex loudness measurements and voice activity, a job working on the file, other versions. |
| GET | `/api/inspector/frames?path=...&start_ms=...&count=...&width=...` | Exact frames one second apart, read from the video. |
| POST | `/api/inspector/delete-preview` | Delete the previews this app made for one file, on every server that has it. Body `{"path"}`. Returns `{"results": [{server_id, server_name, server_type, status, message}]}`, `status` being `deleted`, `none`, `left` (not provably this app's) or `failed`. `400` for a path that isn't a file inside a server library, `409` while a job has the file. |

#### POST /api/inspector/status

**Request:** `{"paths": ["/media/…/file.mkv", …]}`, at most 30 local file paths (a search row's `paths[0]`). Limited to 120
requests a minute.

**Response:** `{"items": {"<path>": {…}}}`. A path that isn't a file inside a server library is `{"in_library": false}`.
Every other one:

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

`quality` comes from the file's name. `preview.state` is `ready`, `missing` or `unknown` (a server couldn't be asked).
`frames` is the BIF's frame count (`null` for trickplay). `markers.state` and its `label` come from the stored markers
only:

| `markers.state` | `label` |
|---|---|
| `not_checked` | Not checked yet |
| `both` | Intro + credits |
| `credits` | Credits set (film), Credits only (episode) |
| `intro` | Intro only |
| `none` | Nothing found |

A file that took longer than 12 seconds to check has `error` instead. `400` for a body that isn't `{"paths": [...]}` or has
more than 30 paths.

#### POST /api/inspector/show

**Request:** `{"paths": ["/media/tv/Show (2024)", …]}`: a show's folders (a search row's `paths`), at most 10.

**Response:** `{"seasons": [{"season": 1, "label": "Season 1", "episodes": [{"path", "code": "E01", "episode": 1, "markers": {"state", "label"}}]}]}`,
seasons in order with Specials last, read from the folders on disk. `400` when no path is a folder inside a server library.

#### GET /api/inspector/file

**Query:** `path`, the file's local path.

**Response:** `canonical_path`, `exists` (`false`: gone from disk; `null` for a path that is neither in a library nor in
the marker store), `in_library`, `known` (the marker store has it), `title` (from its folders, for example "Blood Legacy
(2024) · S01E01"), `kind` and `quality`. For a file that is there and in a library it also has:

| Field | Meaning |
|---|---|
| `duration_ms` | The stored duration, else the preview's frames × interval. |
| `previews` | One row per server holding the file. See below. |
| `preview` | The row the thumbnails are drawn from (the first BIF that is there, else trickplay). Its `interval_ms` is checked against the file's length: a BIF header that leaves the interval out, or differs from length ÷ frames by more than a quarter, gets length ÷ frames. |
| `versions` | `[{path, label, current}]` when the server keeps several versions of the item on this disk. |
| `job` | The pending or running job for this file (`id`, `kind`, `status`, `name`, `percent`), or `null`. |
| `loudness` | Per-server Plex audio measurements, read without starting analysis or changing metadata. See below. |
| `voice` | One row per Plex server that has the file: whether Plex has voice activity for it. See below. |

Each `previews` row has `server_id`, `server_name`, `server_type`, `kind` (`bif` or `trickplay`), `path` (Plex's bundle BIF,
Emby's BIF next to the video, Jellyfin's sheet folder), `exists`, `note` (why there is no path, for example "Plex hasn't
analysed this file yet"), `error` (for example "Couldn't reach Jellyfin"), `versions` and, when it exists, `frame_count`,
`interval_ms`, `file_size`, `created_at` (plus `tile_width`, `tile_height`, `sheets_dir` for trickplay). Each server is
waited for at most 8 seconds.

Each `loudness` row has `server_id`, `server_name`, `server_type`, `enabled` (this file's library switch, not database write
readiness), `source`, `source_note`, `state`, `note` and `streams`. `state` is `available`, `not_analysed`, `partial`,
`unavailable` or `unsupported`. Each stream has `item_id`, `part_id`, `part_file` (basename), `stream_id`, `index`,
`codec`, `language`, `channels`, `title`, `default`, and a result with `state`, `note`, `analysis_version`,
`normalization_available`, `integrated_lufs`, `true_peak_dbtp`, `lra_lu`, `threshold_lufs` and `gain_offset_db`.
Measurements are finite JSON numbers or `null`. Silence and very short tracks use the strings `"-inf"` and `"inf"`.

`available` means Plex reports measurements. It doesn't prove Plex measured a replacement file of the same size at the same path. Plex's own values show even when loudness is off in this app.

Each `voice` row has `server_id`, `server_name`, `server_type`, `enabled` (this file's library switch), `state` (`ok` or
`unavailable`), `note` (why it is unavailable), `database_note` (why Plex's database couldn't be read) and `parts`. Each part
has `item_id`, `part_id`, `part_file` (basename), `has_voice_activity`, `subtitles`
(`[{stream_id, language, can_auto_sync}]`, external ones only) and `database`, or `null` when it couldn't be read. `database`
holds `mark` and `mark_done` (Plex's record that detection ran), `blob_present` (the data is there), `track`
(`{index, language, why}`, the audio track a job would read) and `written_by_app` (`{version}` when this app wrote the data,
else `null`).

`400` when `path` isn't an absolute path inside the media folder.

#### GET /api/inspector/frames

**Query:** `path` (required), `start_ms` (default 0), `count` (1-14, default 7), `width` (160, 240, 320 or 480; default
320). Limited to 120 requests a minute.

**Response:** `{"path", "start_ms", "step_ms": 1000, "frames": [{"t_ms": 5557000, "src": "data:image/jpeg;base64,…"}]}`.
Fewer frames when the video ends first. Works for a file with no preview. Nothing is written next to the media.

The file must be a video inside a server library and the media folder (no `..`), and the app must already know it. At most
two reads run at a time, and one still running after 30 seconds is stopped. HDR10 and HLG frames use the previews'
tone-mapping setting. `400` for a bad query or a path that isn't a video in a library. `404` for a file the app doesn't
know. `502` when ffmpeg can't read the frames. `503` when both reads were busy for 2 seconds (the page asks again).

### Webhook endpoints

Inbound webhook endpoints for Radarr, Sonarr, Plex, Emby, Jellyfin and custom integrations. Each call must carry the access
token or the `webhook_secret`, sent as an `X-Auth-Token` header, an `Authorization: Bearer` header, the password of HTTP
Basic auth, or a `?token=` query parameter (for senders that can't set headers). They never need a CSRF token.

Use `POST /api/webhooks/incoming` as the single URL for every server. It detects the sender (Plex, Emby, Jellyfin, Sonarr,
Radarr, templated path). Use `POST /api/webhooks/server/{server_id}` when two servers share a path. The URLs for each server type
below also work. See [Webhook configuration](multi-server.md#webhook-configuration-per-vendor) for each server type.

#### Webhook delay parameter

Every ingestion route (`POST /api/webhooks/radarr`, `/sonarr`, `/sportarr`, `/custom`, `/plex`, `/incoming` and
`/server/{server_id}`) accepts an optional `delay=<seconds>` in the query string. The value is a whole number from 1 to
3600. Anything else returns `400`. Without it, the `webhook_delay` setting applies. Use `delay=1` for the shortest wait.

Examples: `/api/webhooks/radarr?delay=30`, `/api/webhooks/incoming?token=YOUR_TOKEN&delay=30`,
`/api/webhooks/server/plex-main?delay=30`. Use `&delay=30` when another query parameter is already present.

| Routes | How the wait works |
|---|---|
| `/radarr`, `/sonarr`, `/sportarr`, `/custom`, `/plex` | Each new file resets the batch's deadline, using that request's delay. The latest request sets the timer. A batch can wait at most the greater of 600 seconds and the longest delay accepted into it, counted from its first file. Late arrivals can get less than the full delay. Arrivals after the limit open a new batch. Ignored duplicates don't reset the deadline. |
| `/incoming`, `/server/{server_id}` | Each resolved file version keeps its own job and deadline. The wait starts when the job is created, after any server lookup needed to resolve the payload. Later arrivals don't reset other jobs' deadlines. Duplicate suppression still applies. |

Pending webhook deadlines survive a restart while **Restart recovery** is on. Processing still honors Pause all and worker availability. **Start now** skips
the remaining wait. Automatic retries use their own retry backoff, and **Reprocess** starts without the batching delay.
The initial media server scan request on source-specific import routes is immediate. The delay controls job processing.

#### POST /api/webhooks/incoming

Universal webhook router. It classifies the request body (Plex, Emby, Jellyfin, Sonarr, Radarr or generic `{path: ...}`) and
dispatches to every server that owns the resolved path.

Returns `202` with `status: "queued"`, `kind`, `canonical_path` and `job_id` for one resolved version. Several versions
return a `jobs` array and `version_count`. Jobs wait for the [webhook delay](#webhook-delay-parameter). A duplicate
notification returns `202` with `status: "ignored_duplicate"`, and a noise event `202` with `status: "ignored"`. `400` for
an unrecognised payload or an invalid delay, `401` for bad authentication, `413` for a payload above 1 MiB.

#### POST /api/webhooks/server/{server_id}

Same as `/api/webhooks/incoming`, pinned to one configured server. Use it when two servers (for example Plex and Jellyfin)
own the same path and the sender can't tell them apart. `404` when the server id isn't configured.

#### POST /api/webhooks/radarr

Receive a Radarr webhook.

**Download event request:**

```json
{
  "eventType": "Download",
  "movie": {
    "title": "Inception",
    "folderPath": "/movies/Inception (2010)"
  }
}
```

**Response (202):** `{"success": true, "message": "Job created for 'Inception'"}`

**Test event:** `{"eventType": "Test"}` returns `200` `{"success": true, "message": "Radarr webhook configured successfully"}`.

#### POST /api/webhooks/sonarr

Same authentication and responses as Radarr.

```json
{
  "eventType": "Download",
  "series": { "title": "Breaking Bad" },
  "episodeFile": { "relativePath": "Season 01/S01E01.mkv" }
}
```

#### POST /api/webhooks/custom

A custom payload from any tool (Tdarr, scripts). Takes one or more file paths.

Single file:

```json
{
  "file_path": "/media/movies/Movie (2024)/Movie.mkv"
}
```

Multiple files:

```json
{
  "file_paths": [
    "/media/tv/Show/Season 01/S01E01.mkv",
    "/media/tv/Show/Season 01/S01E02.mkv"
  ],
  "title": "Optional display label"
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `file_path` | string | One of `file_path` or `file_paths` | A single absolute file path. |
| `file_paths` | array of strings | One of `file_path` or `file_paths` | Several absolute file paths. |
| `title` | string | No | Display label for history and jobs. |
| `eventType` | string | No | `"Test"` verifies connectivity. |

**Response (202):** `{"success": true, "message": "Job created for 1 file"}`

**Test event:** `{"eventType": "Test"}` returns `200` `{"success": true, "message": "Custom webhook configured successfully"}`.

**Error (400):** `{"success": false, "error": "Payload must include 'file_path' (string) or 'file_paths' (array of strings)"}`

#### POST /api/webhooks/plex

Receive a native Plex webhook (needs Plex Pass). Plex posts `multipart/form-data` with a `payload` part holding the JSON
event. Only `library.new` events trigger work. Other events (`media.play`, `media.rate`, `library.on.deck`, and so on)
return `200` and are ignored. A synthetic `test.ping` event is recorded in the history and otherwise ignored.

`library.new` payload (excerpt):

```json
{
  "event": "library.new",
  "owner": true,
  "Metadata": {
    "ratingKey": "153037",
    "type": "movie",
    "title": "Some Movie",
    "Media": [{ "Part": [{ "file": "/data/movies/Some Movie/Some Movie.mkv" }] }]
  }
}
```

When `Media[].Part[].file` is missing, the app fetches the item by `ratingKey` from Plex to get the file paths.

When the app can tell which of your Plex servers sent the event, the job covers that server only. To cover every server
that has the file, use [`/api/webhooks/incoming`](#post-apiwebhooksincoming).

Authentication is the same as the other webhook endpoints. Plex can only send a `?token=` query parameter, so the
registered URL carries the webhook secret, which registering creates if there is none. It never carries the access token.

> [!IMPORTANT]
> If push notifications are disabled on your Plex server, Plex drops library events. Enable **Enable mobile push
> notifications** under Plex Web → Settings → General. See the
> [Auto-trigger from Plex guide](guides.md#auto-trigger-from-plex-no-sonarrradarr).

#### POST /api/settings/plex_webhook/register

The three `plex_webhook` routes below need a signed-in session or the access token, also before setup is finished.

Registers the direct Plex webhook with the plex.tv account of a Plex server, using that server's token. The registered URL
points at `/api/webhooks/server/{server_id}` and carries the webhook secret. The server's earlier webhook entries are
removed: its saved address, and `/api/webhooks/plex` and `/api/webhooks/incoming` on the old and new host. A URL another
Plex server has saved stays.

**Request:**

```json
{ "server_id": "plex-household", "public_url": "http://your-host:8080" }
```

Both fields are optional. `server_id` defaults to the first Plex server. `public_url` defaults to the URL saved on the
server (`output.webhook_public_url`), or else the address of this request. Only its scheme and host are kept, and the result
is saved on the server entry.

**Response (200):** `{"success": true, "server_id": "...", "registered_in_plex": true, "public_url": "..."}`

**Errors:**

- `400` with `reason` `missing_token` or `missing_url`
- `403` with `reason: "plex_pass_required"`
- `404` with `reason: "server_not_found"`
- `502` when the call to plex.tv failed

#### POST /api/settings/plex_webhook/unregister

Removes the direct Plex webhook, and the server's legacy entries on the same host, from the server's plex.tv account.
Optional `server_id` as above. Returns
`{"success": true, "server_id": "...", "registered_in_plex": false}`.

#### GET /api/settings/plex_webhook/status

Checks the live state. Optional `?server_id=`. Returns the saved public URL, whether it is registered with Plex, and Plex
Pass detection.

```json
{
  "server_id": "plex-household",
  "server_name": "Household Plex",
  "registered_in_plex": true,
  "public_url": "http://your-host:8080/api/webhooks/server/plex-household",
  "default_url": "http://your-host:8080/api/webhooks/server/plex-household",
  "has_plex_pass": true,
  "error": null,
  "error_reason": null,
  "warning": null
}
```

#### GET /api/settings/emby_webhook/info and GET /api/settings/jellyfin_webhook/info

The URL and authentication details to enter in Emby's webhook setup or Jellyfin's Webhook plugin. Needs `?server_id=`
(`400` without it or for a server of the other type, `404` for an unknown server).

To run a Recently added scan now, call `POST /api/schedules/{id}/run` on the scanner schedule.

#### GET /api/webhooks/history

Recent webhook events, newest first, at most 100. For an event with `status: "triggered"` (a batch that was processed), the
response can include `job_id`, `path_count` and `files_preview` (up to 20 file names), so the UI can show which files were
in the batch. The same lists are on the Dashboard job queue (expand a row such as "Sonarr: N files") and on
**Tools → Webhook activity**.

`server_id`, `server_name` and `server_type` name the server the webhook is pinned to or came from. `server_id` is `"all"`
for a webhook meant for every server.

```json
{
  "events": [
    {
      "timestamp": "2026-02-12T10:30:00+00:00",
      "source": "sonarr",
      "event_type": "Download",
      "title": "sonarr",
      "status": "triggered",
      "job_id": "abc-123",
      "path_count": 3,
      "files_preview": ["S01E01.mkv", "S01E02.mkv", "S01E03.mkv"],
      "server_id": "all"
    }
  ]
}
```

#### DELETE /api/webhooks/history

Clears all webhook history. Returns `{"success": true}`.

### Error responses

Errors return a JSON object with an `error` message. Some add fields such as `message`, `reason`, `hint`, `ok: false` or
`success: false`. A connection test or a sign-in to a server that fails answers `200` with `ok: false` and `error`.

```json
{"error": "Error message"}
```

| HTTP status | Meaning |
|-------------|---------|
| `400` | Invalid request data, or a missing or stale CSRF token on a browser request. |
| `401` | Missing or invalid token: `{"error": "Authentication required"}`. |
| `404` | Unknown job, schedule, server or other resource. |
| `409` | The request conflicts with the current state, for example a stale worker-group `revision`. |
| `429` | Rate limit hit (see [Rate limiting](#rate-limiting)). |
| `500` | Internal error. This app's log has the details. |
| `503` | The config folder isn't writable. |

---

## WebSocket events

The Dashboard uses Flask-SocketIO for live updates. The client connects to the `/jobs` namespace and must be signed in.

```javascript
const socket = io('/jobs', {
    transports: ['websocket', 'polling'],
    reconnection: true
});
```

Events on `/jobs` (the payload is the object itself):

| Event | Payload |
|-------|---------|
| `job_created`, `job_started`, `job_updated`, `job_completed`, `job_failed`, `job_cancelled` | The job object. |
| `job_progress` | `{job_id, kind, progress, publishers}` |
| `job_paused`, `job_resumed` | `{job_id, paused}` |
| `job_deleted` | `{job_id}` |
| `jobs_cleared` | `{count}` |
| `worker_update` | `{workers: [...]}`, the worker status rows. |
| `processing_paused_changed` | `{paused}`: Pause all or the pause schedule started or ended. |

Example `job_progress` payload:

```json
{
  "job_id": "job-123",
  "kind": "loudness",
  "progress": {
    "percent": 50.0,
    "processed_items": 50,
    "total_items": 100,
    "current_item": "Checking Plex loudness…",
    "current_files": ["/media/movies/Film.mkv"]
  },
  "publishers": []
}
```

Loudness and voice activity jobs include `progress.current_files` in events and job snapshots: the canonical local paths currently being
checked or processed, at most one per active slot (a path can appear twice while two slots use it). The Inspector uses them
to follow library jobs and webhook jobs whose sender paths differ from local paths, and refreshes results when the job
ends.

The `/logs` namespace streams log lines as `log_message` events, filtered by level. Send `set_level` with
`{"level": "INFO"}` (`DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`) to change the minimum level. New connections start
at the configured `log_level`.

---

## Other endpoints

Mostly routes the web UI calls, listed so you can drive them from scripts. They need the access token, except the ones
marked "No token needed".

### Auth & token management

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/auth/status` | Session state and sign-in method, used by the UI on page load. No token needed. |
| POST | `/api/auth/login` | Sign in with `{"token": "..."}` (cookie session, for browsers; needs the page's CSRF token). Returns `{"success": true}`, or `401` `{"success": false, "error": "Invalid access token"}`. No token needed. |
| POST | `/api/auth/logout` | End this browser's session. No token needed. |
| POST | `/logout` | Sign this browser out (the nav's **Sign out**, with the page's CSRF token). `GET /logout` only shows a "Sign out?" page. |
| POST | `/api/token/regenerate` | Replace the access token. Returns `{success: true, token: ...}` with the new token, the only time it is shown, and signs every browser out. `409` when `WEB_AUTH_TOKEN` is set. |
| POST | `/api/token/set` | Set a custom token, at least 8 characters. Returns `{success: false, error: ...}` on a validation failure. |

### Jobs (beyond [Jobs endpoints](#jobs-endpoints))

| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/jobs/manual` | **Process a file or folder.** `{"file_paths": ["/a.mkv", "/tv/Show"], "force_regenerate": false, "priority": 2, "server_id": "..."}`. Optional `redo_older`: a list of `previews` and `chapter_thumbnails`, to redo only what an earlier version of this app made. Folders are expanded to the video files inside. Bypasses library scanning. Paths must be inside `MEDIA_ROOT`. `201` with the job. |
| GET | `/api/media/search` | Backs the Process a file or folder search. `?q=` (at least 2 characters), optional `?server_id=` to scope to one server. Searches every enabled server and returns `{results: [{kind: "show"\|"movie"\|"episode", title, year, paths: [local container paths], child_count, servers: [{id, name, type}]}]}`. Shows resolve to their folders. The same item from several servers is merged into one row (union of paths and servers). |
| POST | `/api/jobs/{id}/reprocess` | Run a finished job again with the same config: `201` with the new job (an Intro & Credits job keeps its schedule). `409` while it is pending or running. A Check servers job is queued like `POST /api/markers/reconcile` and answers the same way (`202` `{"job_id", "already_queued"}`). **Re-run job** turns Pause all off. The pause schedule still applies. |
| POST | `/api/jobs/{id}/fire-webhook-now` | Skip the initial wait on a pending webhook job (source-specific batches and `/incoming` and `/server/{server_id}` jobs). `202` when dispatched, `404` when no pending webhook timer exists for the job. |
| POST | `/api/jobs/chapter-warnings/dismiss` | Hide the Dashboard's chapter-issue banner for every job that raises it now. Jobs with chapter issues that finish later raise it again. Returns `{"dismissed": n}`, the number of jobs marked. |
| GET | `/api/jobs/{id}/logs` | Paginated log stream: `?offset=&limit=` (limit at most 5000), or `?last=N` for the tail. |
| GET | `/api/jobs/{id}/files` | Per-file outcomes, paginated with `?page=&per_page=` (`per_page` at most 500), with optional `?outcome=` and `?search=` filters. `?view=requested` lists the complete selected paths instead of recorded outcomes (search and pagination work). Requested paths don't mean processing completed. The list holds at most 5000 rows for each outcome. Past that, `list_truncated` is true, `truncated_outcomes` names the outcomes that are full, and `processed_total` still counts every file. |
| POST | `/api/jobs/cancel-bulk` | Cancel several pending, paused or running jobs. Body `{"job_ids": ["..."]}` (1 to 500 ids, otherwise `400`). Finished and unknown jobs are skipped. Returns `{"cancelled": [ids], "skipped": [{"id": "...", "reason": "not_found" \| "not_active (<status>)"}]}`. |
| POST | `/api/jobs/clear` | Delete finished jobs. Optional body `{"statuses": ["completed", "failed", "cancelled"]}` (default: all three), or `{"job_ids": ["..."]}` to delete only those jobs (not both). With `job_ids`, only finished jobs are removed. Others come back in `skipped`. Returns `{"success": true, "cleared": N}`. The `job_ids` form also returns `removed` (ids deleted, including finished retry rows of a cleared job) and `skipped` (`[{"id": "...", "reason": "not_found" \| "not_finished (<status>)" \| "retry_in_progress"}]`). |
| GET | `/api/jobs/stats` | Counts of visible jobs: `total`, `pending`, `running`, `completed`, `failed`, `cancelled`. Retry attempts aren't counted separately. |
| GET | `/api/jobs/workers` | Current worker snapshot: type, state, current item, `group_id`, `group_name`, `group_resource`, `retiring`, and for a node's worker `node` (`{"id", "name"}`), `node_state` and `node_cause` (why an offline node is offline, for example `restarting` or `rate_limited`). `node` is `null` for this app's own workers. Busy workers include their `job_id` and `current_file`. `job_kind` and `paused` reflect that job's current state. Idle workers have no job or file. Pause all is separate. |
| POST | `/api/workers/add` and `/api/workers/remove` | Scale by type: `{"worker_type":"CPU"\|"GPU","count":N,"group_id":"..."}`. Changes a saved group. Leave out `group_id` only when exactly one group matches the resource. An ambiguous selection returns `409`. Busy workers that are removed finish their current file. |
| POST | `/api/jobs/{id}/workers/add` and `/api/jobs/{id}/workers/remove` | The same, for a running job. Select the group as above. Changes the shared saved group. |

### Library Health

The Library Health page (`/library-health`) uses these routes.

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/library-health` | Cached check results for every server, plus the running check, `last_error`, `next_nightly_at`, `nightly_enabled`, `servers_configured` and `path_job_limit`. |
| POST | `/api/library-health/check` | Start a check of every server. `202` with `{"started", "progress"}`. `started` is `false` when a check is already running. |
| POST | `/api/library-health/cancel` | Ask the running check to stop. Returns `{"cancelled": bool}`. |
| GET | `/api/library-health/files` | One page of a library's to-do files for a feature. Query: `server_id` and `library_id` (required), `feature` (`previews`, `chapters`, `loudness`, `voice`, `intro` or `credits`), `q` (up to 200 characters), `offset` (0 or more), `limit` (default 100, 1-500), `not_showing` (`1` or `0`). Returns `{"total", "files": [{"path", "title"}]}`. `400` for an invalid parameter. |
| POST | `/api/library-health/plex-reread` | Ask Plex to re-read the items whose previews exist but aren't showing. Body `{"server_id": "..."}`. `202` with `{"started": true, "progress"}`. `400` without `server_id`. |
| POST | `/api/library-health/chapters-job` | Start preview jobs for the chapter thumbnails a library still needs. Body `{"server_id", "library_id"}`. Existing previews are skipped. `202` with `{"started": true, "files": n}`. `400` when nothing is left to do or chapter thumbnails are off for the server. `404` for an unknown server. |

### Older results

What an upgrade can redo ([After an upgrade, will files be redone?](faq.md#after-an-upgrade-will-files-be-redone)).
`{feature}` is `previews`, `chapter_thumbnails`, `intro_credits`, `loudness` or `voice`.

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/results-versions` | `{"features": [{key, label, count, since, line, offer, show, enabled}]}`. |
| POST | `/api/results-versions/{feature}/redo` | Redo only the older results, or return the job already doing it. `202` with `{"job_ids"}`. `400` when the feature is off on every server, `404` for an unknown feature. |
| POST | `/api/results-versions/{feature}/keep` | Keep the older results. `{"ok": true}`. `404` for an unknown feature. |

### Pause schedule

| Method | Endpoint | Description |
|---|---|---|
| GET, POST | `/api/quiet-hours` | Read or write the pause schedule (**Settings → Pause schedule**). Body: `{"enabled": bool, "windows": [{"start": "HH:MM", "end": "HH:MM", "days": ["mon","tue",...]}]}`. `days` are the day a window starts (`mon` to `sun`; leave out for every day), so Monday 23:00-07:00 ends Tuesday morning. The response adds `day_basis: "start"` and `currently_in_quiet_window`. |

### Settings & setup

| Method | Endpoint | Description |
|---|---|---|
| PUT | `/api/settings/log-level` | Change the log level while running: `{"log_level": "DEBUG"\|"INFO"\|...}`. |
| POST | `/api/settings/validate-local-path` | Check a mount or volume path before saving (exists and readable). |
| POST | `/api/settings/validate-plex-config-folder` | Check a Plex config folder (looks for `Media` and `Media/localhost`). Body `{"path": "..."}`. |
| POST | `/api/settings/validate-jellyfin-config-folder` | Check a Jellyfin config folder. Body `{"path": "..."}`. |
| GET | `/api/settings/backups` | List the backups of each config file (`settings.json`, `schedules.json`, `webhook_history.json`, `setup_state.json`), and whether a restored Intro & Credits database waits for a restart (`markers_restore_pending`). |
| POST | `/api/settings/backups/restore` | Restore a backup of one config file. Body `{"file": "settings.json", "backup": "<filename from the list>"}`. Without `backup` the newest is restored. The current file is backed up first. A backup that can't be read, or one a newer version saved, is refused with `409` and nothing changes. |
| POST | `/api/settings/full-backup/download` | Download a zip of `settings.json`, `schedules.json`, `webhook_history.json`, `auth.json` and the Intro & Credits database (the files that exist). Browser session only: an access token header is refused. |
| POST | `/api/settings/full-backup/restore` | Restore from a zip made by the download. Multipart field `backup`, up to 2 GiB. Browser session only. Everything is checked first, and a zip that fails a check is refused with nothing changed. Each current file is backed up first. The Intro & Credits database goes in at the next start. Answers `{success, restored, markers_restore_pending}`. |

### Servers (beyond [Multi-media-server endpoints](#multi-media-server-endpoints))

| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/servers/{id}/test-connection` | Test a saved server's connection again. An optional body `{url, verify_ssl, auth}` is tested over the saved values and not stored. A new scheme, host or port needs its token or sign-in in `auth`. |
| PATCH | `/api/servers/{id}/enabled` | Turn a server on or off without deleting it. Body `{"enabled": true\|false}`. Returns `{"server_id", "enabled"}`. |
| POST | `/api/servers/{id}/vendor-extraction` | Turn the server's own preview generation during its scans off or on. Body `{"scan_extraction": true\|false}`. |
| POST | `/api/servers/{id}/scheduled-trickplay` | Jellyfin only. Turn the scheduled trickplay task off or on. Body `{"enabled": true\|false}`. |
| GET | `/api/servers/{id}/vendor-extraction/status` | Current aggregate state, for example "stopped on 3/5 libraries". Answers 502 `{error}` when the libraries can't be read. |
| POST | `/api/servers/{id}/trickplay-options` | Jellyfin only. Set the server-wide tile width, tile height and interval to the ones this app writes, and add its width to the resolution widths. No library setting changes. Returns `{ok, error, before, after}`. |
| POST | `/api/servers/{id}/trickplay-fix-all` | Jellyfin only. Apply all recommended trickplay settings. No body. It doesn't install the plugin (`/install-plugin` does). Returns `{ok, steps, error}`. |

### Preview files (BIF viewer)

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/bif/search?q=` | Search Plex for media and report which items have a BIF. At least 2 characters. Limited to 10 per minute. |
| GET | `/api/bif/info?path=` | Header data of a `.bif` file (frame count, interval). |
| GET | `/api/bif/frame?path=&index=` | One JPEG frame (zero-based `index`) from a `.bif` file. |

`path` must end in `.bif` and sit in the Plex config folder or a server's library folders. Anything else returns `400`.

### Webhooks (beyond [Webhook endpoints](#webhook-endpoints))

| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/webhooks/sportarr` | Sonarr-compatible feed for [Sportarr](https://github.com/Sportarr/Sportarr). Falls back to a flat `filePath`. |
| GET | `/api/webhooks/pending` | Pending webhook waits: batch or job key, countdown and queued paths. |
| POST | `/api/webhooks/pending/{debounce_key}/fire-now` | Skip the initial timer and dispatch the pending webhook job now. |

### System & diagnostics

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/system/timezone` | Container timezone and its source (the `TZ` variable or `/etc/localtime`). |
| GET | `/api/system/media-servers` | Connection state of every server: `{servers, cached, ttl}`. Each server has `id`, `name`, `type`, `enabled`, `url`, `status` and, when known, `error` or `server_id`. |
| GET | `/api/system/vulkan` | Vulkan check: `device`, plus `warning` (HTML) when Dolby Vision Profile 5 previews will come out with wrong colors. |
| GET | `/api/system/vulkan/debug` | Plain-text diagnostic bundle to attach to GitHub issues (Dolby Vision Profile 5 troubleshooting). |
| GET | `/api/system/config-health` | Whether the config folder is writable, plus advisories and unhealthy media mounts (used by the Dashboard banner). |
| POST | `/api/system/config-health/dismiss` | Dismiss one non-fatal config-health advisory for good. |
| POST | `/api/system/rescan-gpus` | Probe all GPUs again (refreshes the `gpu_config` candidate list). Returns `gpus`, `gpu_check_unfinished` and `gpu_check_error`. |
| GET | `/api/system/version` | `current_version`, `latest_version` (`null` when GitHub can't be reached), `update_available`, `install_type`, `label` (the version as the navbar shows it) and `state` (`update`, `current`, `unreleased` or `unknown`). |
| GET | `/api/system/browse` | Folder picker: lists sub-folders of `?path=` (default `/`). `?include_files=1` also returns video files (each entry has `is_dir`). `?show_hidden=1` includes dot entries. System folders (`/proc`, `/sys`, and so on) are denied. |
| GET | `/api/system/notifications` | The notification list (health checks, deprecations, warnings). |
| POST | `/api/system/notifications/{id}/dismiss` | Dismiss until the next restart. `400` for an id the app doesn't show. |
| POST | `/api/system/notifications/{id}/dismiss-permanent` | Dismiss for good (stored in settings). `400` for an unknown id, and for `media_mount_unhealthy` (a media folder that looks empty or unmounted) and `gpu_keeps_failing_<device>` (a GPU whose last 5 files ran on the CPU), which can only be dismissed until the next restart. A dismissed **Settings migrated** notice comes back after the next upgrade that changes the settings format. |
| POST | `/api/system/notifications/reset-dismissed` | Clear all permanent dismissals. |
| GET | `/api/system/whats-new` | Release notes since the version you last saw: `{has_new, entries}`. |
| POST | `/api/system/whats-new/dismiss` | Mark the current version's notes as seen. |
| GET | `/api/logs/history` | Saved log history: `?limit=` (default 500, max 2000), `?level=` (minimum level) and `?before=` (an ISO-8601 timestamp, to page back). Reads `app.log` and its rotated files; `has_more` says whether an older matching line exists. |

---

## Rate limiting

Wrong access tokens and webhook secrets are limited: 10 a minute per client address in the `Authorization` and
`X-Auth-Token` headers, 10 a minute on webhooks, 5 a minute on the sign-in page, 10 a minute on `POST /api/auth/login`,
and 60 a minute from one network connection, such as a reverse proxy. Over a limit, the answer is `429` until the
minute is up, also for the right one. The exception is a webhook with the right webhook secret, which is always
accepted. A right token or secret never counts.

These endpoints are also limited on every call, per client address:

| Endpoint | Limit |
|----------|-------|
| `POST /api/inspector/status`, `GET /api/inspector/frames` | 120 per minute |
| `POST /api/inspector/show` | 60 per minute |
| `POST /api/inspector/delete-preview` | 30 per minute |
| `GET /api/media/search` | 20 per minute |
| `GET /api/bif/search`, `GET /api/bif/servers/{id}/search` | 10 per minute |

Dashboard polling endpoints have no limit. A request over the limit gets `429`.

---

[Back to Docs](README.md) | [Main README](https://github.com/stevezau/media_preview_generator/blob/dev/README.md)
