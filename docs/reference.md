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
- [Live update events](#live-update-events)
- [Rate limiting](#rate-limiting)

---

## Configuration priority

All settings are stored in `/config/settings.json`.

On the first start, some environment variables are [copied into it](#variables-copied-on-the-first-start). After that,
change settings in the web UI. [Infrastructure variables](#infrastructure-variables) are never copied and apply on every
start.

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
| `enabled` | Default `true`. |
| `verify_ssl` | Default `true`. |
| `timeout` | Request timeout in seconds, 1 or more. Default `30`. |
| `libraries[].enabled` | The **Previews** switch for that library on the Libraries tab. |
| `path_mappings` | See [Path mappings](#path-mappings). |
| `exclude_paths` | A list of `{"value", "type"}`. `type` is `path` or `regex`. See [Exclude paths](#exclude-paths). |
| `server_identity` | The server's own id, used to route webhooks. |
| `markers` | See [Per-server settings](#per-server-settings-media_serversmarkers). |
| `loudness` | Plex only. See [Plex loudness](#plex-loudness). |
| `voice` | Plex only. See [Plex voice activity](#plex-voice-activity). |
| `health_dismissals` | Ids of the Setup Health checks you dismissed. |

`server_identity` is Plex's `machineIdentifier` or the `ServerId` of Emby and Jellyfin. A successful connection test
saves it. It matters when you have several servers of one type.

Change `health_dismissals` with the `previews-readiness/dismiss` routes.

| `output` key | Servers | Default | Notes |
|---|---|---|---|
| `plex_config_folder` | Plex | none | Plex config folder as this container sees it. |
| `chapter_thumbnails` | Plex | `false` | `true` or `false`. **Chapter thumbnails** in **Servers → Edit → Processing**. |
| `adapter` | all | by server type | `plex_bundle`, `emby_sidecar` or `jellyfin_trickplay`. |
| `save_with_media` | Jellyfin | `true` | `false` writes trickplay into Jellyfin's config folder instead of next to the video. |
| `jellyfin_config_folder` | Jellyfin | none | Jellyfin's config folder as this container sees it, for `save_with_media: false`. |
| `webhook_public_url` | Plex | none | URL Plex posts to for the direct Plex webhook. Set by the register call. |

A save is refused when `plex_config_folder` isn't an absolute path that exists in this container.

`chapter_thumbnails` adds chapter images to Previews jobs and updates Plex's database. It needs Plex Media Server 1.43.4
or newer, and the local database or a Plex database node. See [Plex chapter thumbnails](guides.md#plex-chapter-thumbnails).

| Server | `auth.method` values | Extra fields |
|---|---|---|
| Plex | `token` (stored as `auth.token`; Plex sign-in makes it) | none |
| Emby | `password`, `api_key` | `auth.user_id`, `auth.access_token` |
| Jellyfin | `password`, `quick_connect`, `api_key` | `auth.user_id`, `auth.access_token` |

`GET /api/settings` returns `plex_url`, `plex_token` (masked), `plex_config_folder`, `selected_libraries`,
`path_mappings` and `exclude_paths` from the first Plex server. Change server settings with `/api/servers`.

### Exclude paths

Each server has its own list (`exclude_paths`), set in **Servers → Edit → Exclude paths**. Whole-library jobs and
webhooks skip files that match. Rules are matched against the path in this app (after path mapping).

| Type | Matches |
|---|---|
| Path prefix | Any file under this folder. `/mnt/media/archive` skips everything under it. |
| Regex | The full path against the pattern. `.*\.iso$` skips ISO files. |

A path prefix of `/` matches nothing. To stop using a server, turn the server off.

---

## Processing options

### Worker groups (`worker_groups`)

Edit them in **Settings → Workers** or the setup wizard. See the
[worker guide](guides.md#worker-groups-and-availability).

| Group field | Rules |
|---|---|
| `id` | Unique. 1-80 letters, digits, `_` and `-`, starting with a letter or digit. |
| `name` | 1-80 characters. |
| `enabled` | `true` or `false`. A disabled group keeps its counts and runs no workers. |
| `availability` | `{"mode": "always", "windows": []}` or `{"mode": "scheduled", "windows": [...]}`. |
| `availability.windows[]` | `days`, `start` and `end`. Up to 32 windows per group. |
| `members` | At least one member. |

A scheduled group needs at least one window. In each window:

- `days` is the day the window starts: 0 (Monday) to 6 (Sunday).
- `start` and `end` are `HH:MM` in the app's timezone, and must differ.
- A window may run past midnight.

A group has at most one CPU member, and one member per GPU, on each machine.

| Member field | Rules |
|---|---|
| `id` | Unique within the group. Same character rules as the group `id`. |
| `resource` | `cpu` or `gpu`. |
| `device` | GPU device identifier for a GPU member. `null` for CPU. |
| `count` | 1-64. Remove the member to use zero. |
| `job_types` | At least one of `previews`, `intro_credits`, `loudness`, `voice`. |
| `node` | The `id` of the [node](#nodes) that runs these workers. Leave it out for this app's own devices. |

- GPU members can't take `loudness` or `voice`.
- Up to 64 groups. An empty list means no workers.
- Overlapping windows in one group count once. Different groups and devices add their counts.
- A save is refused when the weekly peak would exceed 64 CPU workers or 64 GPU workers on one machine.

## Nodes

Other machines that run work. Add them on the **Nodes** page. They are stored in `settings.json["nodes"]`. See the
[nodes guide](guides.md#remote-nodes).

| Field | Rules |
|---|---|
| `id` | Set by the app. Worker group members (`node`) and Plex servers (`markers.plex.agent.node_id`) refer to it. |
| `node_uid` | The id the machine reported last. Set by the app. |
| `name` | 1-80 characters, unique. No line breaks, tabs or hidden characters. |
| `url` | The node's `http` or `https` address, for example `http://nuc.lan:9494`. Empty for a node that calls the app. |
| `connects` | `node` for a worker node that calls the app, `address` for any other node. Set by the app. |
| `key` | The node's key. Never returned or logged. |
| `enabled` | `true` or `false`. A paused node is never checked and gets no work. |
| `path_mappings` | Up to 50 rows of `{"app_prefix", "node_prefix"}`. |
| `added_at` | When the node was added. |

- Names that look the same (`Café`, `CAFÉ`) count as one.
- A `url` with a query string, fragment, user name, password or unusable host name is refused with `400`. A trailing `/`
  is dropped.
- The key is the node's `NODE_KEY`, or one made for it. It can be up to 200 printable ASCII characters with no spaces.
- To keep the stored key, post `****` or leave `key` out.
- In `path_mappings`, `app_prefix` is a folder as this app sees it (starts with `/`). `node_prefix` is the same folder
  as the node sees it.
- A Plex database node that starts reporting another id refuses requests and writes nothing.

`nodes_revision` goes up by one on every change. You can't remove a node while a Plex server uses it as its Plex
database node (`409`, naming the server).

### A node's own settings

Set these as environment variables on the node's container: this app's image started with `MODE=node`, or the
[Plex database node](#plex-marker-agent) image.

| Variable | Default | What it does |
|---|---|---|
| `MODE` | none | `node` starts the app's image as a node. |
| `NODE_NAME` | the hostname | The name the node reports. **Add node** suggests it. |
| `APP_URL` | none | Worker role only: the app's address, for example `http://192.168.1.10:8080`. |
| `NODE_CODE` | none | The code from **Add node**, needed the first time with `APP_URL`. |
| `NODE_ROLES` | `worker` (Plex database image: `plex_db`) | `worker`, `plex_db`, or both: `worker,plex_db`. |
| `NODE_KEY` | made on first start | For a node added by address: the key the app sends. |
| `NODE_HOST` | `0.0.0.0` | Listen address inside the container. |
| `NODE_PORT` | `9494` | Listen port inside the container. Change the published port (`-p`) to match. |
| `NODE_TEMP_DIR` | `/tmp/mpg-node` | Where a worker node makes a folder for each file it is sent. |
| `FILE__<NAME>` | none | Sets `<NAME>` from a file, for example `FILE__NODE_KEY=/run/secrets/node_key`. |
| `PUID` / `PGID` | `1000` | The user the node runs as. |
| `PLEX_CONFIG_DIR` | none (set in the Plex database image) | Plex database role: Plex's config folder as the container sees it. |
| `CONFIG_DIR` | `/config` | The node's id, key and loudness undo record. Mount it so they survive an update. |
| `LOG_LEVEL` | `INFO` | How much the node logs. |
| `LOG_FORMAT` | `pretty` | `json` writes one JSON object per line. |

With `APP_URL`, the node calls the app and listens only on `127.0.0.1`. `NODE_HOST` isn't used, and a `NODE_CODE` that
has already been used is ignored.

`NODE_KEY` must be 16-200 printable ASCII characters with no spaces. Without it the node makes one, keeps it in
`/config/node.json` and prints it once in its log.

`NODE_HOST=::` listens on IPv6 only. For `NODE_TEMP_DIR`, use a bigger or faster disk if you need one, or a volume in a
read-only container.

The node's user must be able to read your media. For the Plex database role it must also own Plex's database. The Plex
database image applies `PUID`/`PGID` only through its compose file. With `docker run`, use `--user <uid>:<gid>`.

### Per-GPU tuning (gpu_config)

**Settings → Processing options → GPU device tuning** has one `gpu_config` entry per detected GPU. Set worker counts in
worker groups.

| Field | Type | Description |
|-------|------|-------------|
| `device` | string | GPU device identifier, for example `/dev/dri/renderD128`. |
| `name` | string | Display name, for example "Intel UHD Graphics 630". |
| `type` | string | `nvidia`, `intel`, `amd`, `apple`. |
| `ffmpeg_threads` | int | **FFmpeg threads per worker**: 0-32, `0` = no cap. Default `2`. |
| `enabled`, `workers` | | Don't use these. Use worker groups. |

### Other processing settings

`POST /api/settings` accepts these top-level keys, plus `frame_reuse`, `markers` and the
[webhook keys](#webhook-settings). Other keys are ignored.

- `plex_url`, `plex_token`, `plex_verify_ssl`, `plex_config_folder`, `selected_libraries`, `path_mappings` and
  `exclude_paths` are written to the first Plex server.
- A `plex_url` with another scheme, host or port than the saved one needs `plex_token` in the same request.
- `plex_name` names that server when the save creates it or changes its URL.

| Setting | Settings page | Default | Description |
|---------|---------------|---------|-------------|
| `cpu_threads` | none | `1` | Total CPU workers, 0-64. |
| `gpu_threads` | none | from worker groups | Total GPU workers, 0-64. |
| `incoming_job_priority` | Processing options → Job execution → Incoming job priority | `high` | Priority of jobs from webhooks and Recently added scans: `high`, `normal`, `low` (or `1`, `2`, `3`). |
| `loudness_nice_level` | Processing options → Job execution → Loudness analysis priority | `10` | 0-19. How far loudness analysis gives way to previews and Intro & Credits. `0` = same priority. |
| `webhook_retry_count` | Processing options → Retry policy → Retry count | `5` | Retries for files a server hasn't indexed yet, 0-10. `0` = off. |
| `webhook_retry_delay` | Processing options → Retry policy → Initial retry delay | `30` | Base delay in seconds, 10-300. |
| `auto_requeue_on_restart` | Processing options → Restart recovery → Restart interrupted jobs | `true` | Resume jobs that were running or Pending when the app stopped. |
| `requeue_max_age_minutes` | Processing options → Restart recovery → Max restart age | `720` | 5-1440. Older interrupted jobs are marked failed. |
| `scan_workers` | Processing options → Library scanning → Files checked at once | `0` (Auto) | 0-256. Files a full library job checks at once for an existing preview. |
| `thumbnail_interval` | Processing options → Thumbnails | `10` | Seconds between preview images, 1-60. |
| `thumbnail_quality` | Processing options → Thumbnails | `4` | 1-10, FFmpeg's `-q:v`. Lower is better and larger. |
| `tonemap_algorithm` | Processing options → Thumbnails → HDR tone mapping | `hable` | `hable`, `reinhard`, `mobius`, `clip`, `gamma` or `linear`. |
| `routing_rules` | Processing options → Routing rules | `{"dolby_vision": true, "hdr": false}` | Which [routing rules](guides.md#routing-rules) are on. |
| `selected_libraries` | Servers → Edit → Libraries | all | Plex library ids. |
| `log_level` | Logging | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. |
| `log_rotation_size` | Logging → Rotation size | `10 MB` | Size at which the log file rotates, 1-100 MB. |
| `log_retention_count` | Logging → Retention | `5` | Rotated log files kept, 1-50. |
| `job_history_days` | Logging → Job history → Keep history for | `30` | Days finished jobs are kept, 1-365. |
| `config_backup_keep` | Backups → Backups to keep per file | `10` | Snapshots kept per config file, 1-100. |
| `config_backup_max_age_days` | Backups → Drop backups older than | `0` | Days, 0-365. `0` = off. |
| `exclude_paths` | Servers → Edit → Exclude paths | none | See [Exclude paths](#exclude-paths). |

- `cpu_threads` and `gpu_threads` change the one matching member of your worker groups. They return `400` when several
  groups use that device, or when the change would need the member removed from a shared group.
- `loudness_nice_level` applies from the next file, on worker nodes too.
- `webhook_retry_delay` scales the whole schedule. At 30, retries wait 1 min, 2 min, 5 min, 15 min, then 1 h.
- With `auto_requeue_on_restart` off, interrupted jobs are marked failed, delayed webhook jobs included. Jobs waiting
  for worker capacity come back either way.
- `requeue_max_age_minutes` counts from when the job was last active to when the app stopped. Downtime doesn't count.
- `scan_workers` `0` means 32, or the number of workers if higher. Lower it on a single spinning disk.
- For `thumbnail_quality`, `2` is the best (`1` is treated as `2`).
- A `routing_rules` POST can name some rules; the others keep their state. An unknown rule or a value that isn't `true`
  or `false` returns `400`.
- The `libraries[].enabled` switches of a server take precedence over `selected_libraries`.

Set `sort_by` on a job or schedule (**Processing order**). A preview job or schedule with no value uses `newest`.

| `sort_by` | Order |
|---|---|
| `default` | Previews: the server's order. Loudness and voice activity: folder by folder. |
| `newest` | Newest added to the library first. |
| `oldest` | Oldest added to the library first. |
| `random` | Shuffles the selected libraries and servers together. |

Intro & Credits jobs keep each season together.

### Per-job media filters

**Start new job → Filter media** and scheduled **Whole library** jobs have these, for every job type. They are stored in
the job's or schedule's `config`. The job endpoints for Intro & Credits, loudness and voice activity take them as
`scan_filters`.

| Key | Type | Meaning |
|---|---|---|
| `added_filter` | string | `all` (default), `last_days` or `date_range`. |
| `added_last_days` | integer | Required for `last_days`. Positive. Counted from when each run starts. |
| `added_from`, `added_to` | `YYYY-MM-DD` | Required for `date_range`. Both dates included, in the app's timezone. |
| `latest_seasons` | integer or `null` | TV only. The newest N seasons of each show. |
| `movie_year_from`, `movie_year_to` | integer or `null` | Movies only. Release years 1-9999, inclusive. |

- `added_from` can't be after `added_to`, and `movie_year_from` can't be after `movie_year_to`. Either year may be left
  out.
- `latest_seasons` is counted by season number, per library. Season 0 (Specials) is left out. `null` keeps all seasons.
- The added date is the server's catalog date (`addedAt` on Plex, `DateCreated` on Emby and Jellyfin).
- A file must pass every filter. Latest seasons are chosen first.
- Items missing the information a filter needs are left out, and the job log counts them.
- Webhooks, **Process a file or folder** and Recently added schedules ignore filters.
- Invalid values return `400`. Counts and years must be JSON integers.

### Frame reuse (`frame_reuse`)

Keeps extracted frames so a second server or webhook for the same file doesn't run FFmpeg again. Set it in
**Settings → Processing options → Frame cache across servers**. A POST can name some keys; the others keep their value.

| Field | Default | Description |
|-------|---------|-------------|
| `enabled` | `true` | Off keeps frames for 10 minutes only. |
| `ttl_minutes` | `60` | How long frames stay cached. Minimum 1. |
| `max_cache_disk_mb` | `2048` | Disk limit in MB; oldest entries go first. Minimum 64. |

After you change the thumbnail interval, quality or tone mapping, the next job extracts new frames. Previews already on
disk only change when you **Regenerate** them.

A file a GPU can't process tries your other GPUs, then the CPU
([GPU to CPU fallback](guides.md#automatic-gpu--cpu-fallback)).

---

## Environment variables

### Infrastructure variables (always active) <a id="infrastructure-variables"></a>

| Variable | Default | Description |
|----------|---------|-------------|
| `CONFIG_DIR` | `/config` | Folder for `settings.json`, sign-in and schedules. |
| `WEB_PORT` | `8080` | Web server port. |
| `PUID` | `1000` | User ID (Unraid: `99`). |
| `PGID` | `1000` | Group ID (Unraid: `100`). |
| `TZ` | host's | Timezone, for example `America/New_York`. |
| `UMASK` | `022` | Permission mask for files the app and nodes write. `002` makes them group-writable. |
| `CORS_ORIGINS` | `*`, or none with `AUTH_METHOD=external` | Other sites whose pages may read this app's API in a browser, comma-separated. |
| `HTTPS` | `false` | Set `true` when served over HTTPS, to mark session cookies secure. |
| `WEB_AUTH_TOKEN` | none | A fixed access token. Overrides the one chosen when the app was first opened. |
| `AUTH_METHOD` | `internal` | `internal`, `proxy` or `external`. |
| `AUTH_PROXY_SECRET` | none | Required with `AUTH_METHOD=proxy`: at least 32 random characters that only your proxy sends. |
| `AUTH_PROXY_SECRET_HEADER` | `X-MPG-Proxy-Secret` | Header your proxy puts `AUTH_PROXY_SECRET` in. |
| `AUTH_PROXY_USER_HEADER` | `Remote-User` | Header your proxy puts the user name in. |
| `AUTH_PROXY_LOGOUT_URL` | none | Your proxy's sign-out page, for example `https://auth.example.com/logout`. |
| `FLASK_SECRET_KEY` | auto-generated | Session signing key, saved to `/config/flask_secret.key`. Set it to keep a fixed key across rebuilds. |
| `LOG_FORMAT` | `pretty` | `json` writes one JSON object per line, for log shippers. |
| `PLEX_DATA_ROOT` | `/` | Plex config folders outside this folder are refused. |
| `MEDIA_ROOT` | `/` | Media paths outside this folder are refused. |
| `RATELIMIT_STORAGE_URL` | `memory://` | Where rate-limit counters are kept. |
| `REQUESTS_CA_BUNDLE` | built-in list | Certificate file to trust for every https connection, instead of the built-in list. |
| `CONFIG_BACKUP_KEEP` | `10` | Same as `config_backup_keep`, until you set it in **Settings → Backups**. |
| `CONFIG_BACKUP_MAX_AGE_DAYS` | `0` | Same as `config_backup_max_age_days`, until you set it in **Settings → Backups**. |

- `AUTH_METHOD=proxy` means [your reverse proxy signs users in](#reverse-proxy-sign-in-auth_methodproxy).
  `external` [turns built-in sign-in off](#external-authentication-auth_methodexternal). `internal` is the app's own
  sign-in page.
- With `proxy` or `external`, **Sign out** opens `AUTH_PROXY_LOGOUT_URL`. It must start with `https://`, `http://` or
  `/`, or the app refuses to start.
- `MEDIA_ROOT` covers manual jobs, the Inspector, media folder checks and webhook files. The folder picker still lists
  other folders.
- Use `REQUESTS_CA_BUNDLE` for your own certificate (a [node behind https](guides.md#a-node-behind-a-reverse-proxy),
  Plex, Emby or Jellyfin). Keep the public authorities in the file.

These are for development only:

| Variable | Description |
|---|---|
| `DEV_RELOAD` | `true` starts gunicorn with live reload. |
| `MEDIA_PREVIEW_TEXTDET_MODEL` | Path of the credit text detection model. Default `/app/models/ch_PP-OCRv4_det_infer.onnx`. |
| `MEDIA_PREVIEW_TEXTREC_MODEL` | Path of the credit text reading model. Default `/app/models/latin_PP-OCRv5_rec_mobile.onnx`. |
| `MEDIA_PREVIEW_TEXTREC_SCRIPT_DIR` | Folder of the Chinese/Japanese and Korean models. Default `/app/models`. |
| `MEDIA_PREVIEW_VOICE_MODEL` | Path of the voice activity model. |

Without the Chinese/Japanese and Korean models, credits are read in Latin script only.

### Reverse proxy sign-in (AUTH_METHOD=proxy)

Use this when your proxy has its own sign-in (Tinyauth, Authelia, Authentik) and port 8080 must stay reachable, for
example for Sonarr and Radarr webhooks. People who come through the proxy skip the access token sign-in. Anyone who
reaches port 8080 directly still needs the token.

1. Set these on the container:

   ```yaml
   environment:
     - AUTH_METHOD=proxy
     - AUTH_PROXY_SECRET=<output of: openssl rand -hex 32>
   ```

2. Make your proxy add the secret to every request it forwards. With Caddy and Tinyauth:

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

   With nginx, add this line to the `location` that proxies to the app:

   ```nginx
   proxy_set_header X-MPG-Proxy-Secret "<your secret>";
   ```

3. If your sign-in sends the user name in another header, set `AUTH_PROXY_USER_HEADER`. For Authentik it is
   `X-authentik-username`.
4. Set `AUTH_PROXY_LOGOUT_URL`. Without it, **Sign out** leaves you signed in at the proxy, which signs you straight
   back in.

- A request is signed in only when it carries both the secret and a user header.
- The secret only proves a request came through your proxy. Your proxy must remove any user header the visitor sent, and
  must not add the secret on paths it lets through without sign-in.
- The app refuses to start when `AUTH_PROXY_SECRET` is missing or shorter than 32 characters.
- Webhooks, the CSRF token and the access token for scripts work as usual (see [Authentication](#authentication)).
- [Reverse proxy](guides.md#reverse-proxy) lists the paths to let through without your proxy's sign-in.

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
- **Sign out** opens `AUTH_PROXY_LOGOUT_URL` when set. Without it, sign out at your proxy or VPN.

> [!CAUTION]
> Use `AUTH_METHOD=external` only when a proxy or VPN already controls access. Anyone who can reach port 8080 has full
> access: people who bypass your proxy, and a website open in the browser of someone who can reach the port. If that port
> has to stay open, use `AUTH_METHOD=proxy`.

### Variables copied on the first start

These are copied into `settings.json` once. The Plex ones go to the Plex server's entry.

| Variables | Sets |
|---|---|
| `PLEX_URL`, `PLEX_TOKEN`, `PLEX_CONFIG_FOLDER`, `PLEX_VERIFY_SSL` | The Plex server's connection. |
| `PLEX_TIMEOUT` | The Plex request timeout, 10-3600 seconds. |
| `THUMBNAIL_INTERVAL` or `PLEX_BIF_FRAME_INTERVAL` | `thumbnail_interval`. |
| `THUMBNAIL_QUALITY`, `TONEMAP_ALGORITHM`, `CPU_THREADS`, `LOG_LEVEL` | The setting of the same name. |
| `TMP_FOLDER` | The folder for temporary files. |
| `PLEX_VIDEOS_PATH_MAPPING`, `PLEX_LOCAL_VIDEOS_PATH_MAPPING` | [Path mappings](#path-mappings). Set both. |
| `GPU_SELECTION`, `GPU_THREADS`, `FFMPEG_THREADS` | The GPU list, worker groups and per-GPU `ffmpeg_threads`. |
| `PLEX_LIBRARIES` | The selected libraries. |

The `GPU_*`, `FFMPEG_THREADS` and `PLEX_LIBRARIES` variables log a warning at startup. `REGENERATE_THUMBNAILS`,
`SORT_BY`, `NICE_LEVEL` and `FALLBACK_CPU_THREADS` have no effect.

---

## Webhook settings

Set these in **Automation → Triggers**. For setup see [Webhook Integration](guides.md#webhook-integration).

| Setting | Default | Description |
|---------|---------|-------------|
| `webhook_enabled` | `true` | Turns webhook processing on or off. |
| `webhook_delay` | `60` | Seconds before a webhook job starts: 1-3600 (the slider offers 10-300). |
| `webhook_secret` | empty | Secret for webhook authentication. The access token is used when empty. |
| `webhook_retry_count`, `webhook_retry_delay` | `5`, `30` | See [Other processing settings](#other-processing-settings). |

- A [`delay` URL parameter](#webhook-delay-parameter) overrides `webhook_delay`.
- Registering the Plex webhook makes a `webhook_secret`. It can't equal the access token.
- In `POST /api/settings`, `null` removes the secret. An empty string or `****` keeps it.
- Paths outside each server's enabled libraries are ignored.
- The direct Plex webhook (`/api/webhooks/server/{server_id}`) needs Plex Pass on the server owner's account. Its public
  URL is that server's `output.webhook_public_url`, set by `POST /api/settings/plex_webhook/register`.
- A Recently added scan is a schedule: **Automation → Schedules**, **Files → Recently added** (see
  [Schedules endpoints](#schedules-endpoints)).

> [!IMPORTANT]
> The direct Plex webhook and Recently added schedules trigger only on new library items. They don't detect an in-place
> file upgrade, because Plex keeps the same item when Sonarr or Radarr replaces a file. Use the Sonarr and Radarr webhooks
> (with `On Upgrade`) for that.

---

## Intro & Credits

Writes intro and credits markers to Plex, Jellyfin and Emby. Off by default. For setup, how results are decided and
troubleshooting, see the [Intro & Credits guide](guides.md#intro--credits).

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
| `credits_window.tv_s`, `.movie_s` | int or `null` | `null` | How far from the end to search for credit text, in seconds. |
| `sources` | array | see above | In checking and precedence order. |
| `sources[].id` | string | | `chapters`, `theintrodb`, `introdb`, `skipdb`, `season_audio`, `credits_text` or `server_markers`. |
| `sources[].enabled` | bool | `true` | `theintrodb` is `false` by default. |
| `sources[].api_key` | string | `""` | `theintrodb` only, optional. |
| `sources[].share` | bool | `false` | `theintrodb` only. Sends this app's markers to TheIntroDB. |
| `sources[].share_mode` | string | `"sure"` | `theintrodb` only: `sure` or `mine`. |

See [Sources](guides.md#sources-and-the-publish-rule) for what each source is.

#### Where to search for credits (`credits_window`)

This is **Advanced → Where to look for credits**. `tv_s` is for TV episodes, `movie_s` for movies and unknown files.

- `null` (Automatic): at least the last 450 s of an episode or 900 s of a movie, or the last tenth of a longer file.
- Or `300`, `600`, `900`, `1200`, `1800`. Anything else returns `400`.

Changing it decides files again. See [where it looks](guides.md#where-to-look-for-credits).

#### TheIntroDB key and sharing

- The key is returned as `****`. Posting `****` keeps it. It is never logged.
- A key is up to 200 printable ASCII characters with no spaces.
- Sharing needs a key and the source on.
- `share_mode` `sure` sends times from chapters in the file (after 24 hours) and times you set. `mine` sends only times
  you set in the Inspector.

A partial post merges over the stored settings. To redo older results after an update, see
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
| `enabled` | bool | `false` | On Plex, needs `plex.db_write_confirmed_at`. |
| `library_ids` | array of strings or `null` | `null` | `null` = every library except sports and Plex Photo libraries. |
| `plex.db_write_confirmed_at` | ISO-8601 or `null` | `null` | Set when you accept "Send intro & credits markers to Plex?". |
| `plex.on_plex_redetect` | `"restore"` or `"keep_plex"` | `"restore"` | **When Plex has its own markers.** |
| `emby.on_emby_redetect` | `"restore"` or `"keep_emby"` | `"restore"` | **When Emby has its own markers.** |
| `plex.agent.enabled` | bool | `false` | **Edit → Connection → Plex database.** |
| `plex.agent.node_id` | string or `null` | `null` | A node `id` from [`nodes`](#nodes). |

- `enabled: true` on Plex needs the confirmation already saved or sent in the same request, else `400`.
- To revoke the confirmation, send `enabled: false` in the same `PUT`. Clearing it alone returns `400`.
- A sports library is one with "sport" or "sports" in its name. Photo libraries are skipped even if listed.
- `restore` ("Use this app's markers") writes over the server's own markers.
- `keep_plex` ("Keep Plex's") and `keep_emby` ("Keep Emby's") keep them, per type. Emby needs the Media Preview Bridge
  for Emby plugin.
- A marker you adjust or lock in the Inspector is written either way.
- With `plex.agent.enabled`, the node in `node_id` opens this Plex's database. That covers Intro & Credits, chapter
  thumbnails, loudness, voice activity and Library Health counts. It needs `node_id` (`400`).
- A newly chosen node must exist and, once it has answered, have its Plex database role on (`400`).

### Plex database node <a id="plex-marker-agent"></a>

Use one when Plex is on another machine. Pick the one for that machine:

| Plex runs on | Use |
|---|---|
| Linux or Docker | The container `ghcr.io/stevezau/plex-marker-agent`, in `nodes/plex-db/` ([README](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/plex-db/README.md)) |
| Windows | The [Windows program](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/windows/README.md) |
| macOS | The [macOS program](https://github.com/stevezau/media_preview_generator/blob/dev/nodes/macos/README.md) |

It takes [a node's own settings](#a-nodes-own-settings), plus:

| Variable | Notes |
|---|---|
| `AGENT_TOKEN` | Used when `NODE_KEY` isn't set. |
| `AGENT_PORT` | Used when `NODE_PORT` isn't set. |
| `PLEX_CONFIG` | Compose only, required. Plex's config folder on the node's host, mounted at `/plex`. |
| `AGENT_BIND` | Compose only. Host address to publish on. Default `0.0.0.0`. |

### Jobs

Intro & Credits jobs have `kind` `intro_credits`. They share the queue, priorities, pause and cancel of other jobs
([Jobs endpoints](#jobs-endpoints)). The job's `config` holds these, plus any
[media filter](#per-job-media-filters) keys:

| Key | Type | Notes |
|---|---|---|
| `kind` | `"intro_credits"` | |
| `source` | string | `manual`, `schedule`, `inspector`, `inspector_season`, `reconcile`, `recently_added`, `results_versions`, or a webhook source (`sonarr`, `radarr`, `plex`, `retry`, and so on). |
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

[Check servers](guides.md#check-servers) runs daily at 04:30 by default. You can also start it with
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
| `markers_left_to_job` | Left to another job | A paused job is detecting this file's markers. Run the job again later if the file still needs it. |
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

Several sources are joined with `+`, in your source order. Your own marker is `user`.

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

**Body:** `libraries` (`[{"server_id", "library_id"}]`) or `file_paths` (inside `MEDIA_ROOT`). With neither, the job
covers every library Intro & Credits goes to.

Optional fields:

- `priority`: `1`-`3` or `high`/`normal`/`low`, default `low`
- `force`, `redo_older`
- `library_name`: the job title
- `scan_filters`: [media filters](#per-job-media-filters)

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
| `enabled` | bool | Default `false`. |
| `library_ids` | array of strings or `null` | `null` = every movie and TV library. Other library types are refused. |

Loudness needs Plex Media Server 1.43.4 or newer. It needs Plex's database on this machine, or a Plex database node
(`markers.plex.agent`, version 1.3.0 or newer).

### Jobs

Loudness jobs have `kind` `loudness` and share the queue, priorities, pause and cancel
([Jobs endpoints](#jobs-endpoints)). `config` holds:

- `kind`, `source`, `file_paths`
- `libraries`: empty with no `file_paths` = every library loudness goes to
- `server_id`, when the job is for one server
- `sort_by` and `redo_older`, when set
- any [media filter](#per-job-media-filters) keys

| Outcome | Meaning |
|---|---|
| `loudness_written` | A track was analysed and stored, or the item was marked analysed. |
| `loudness_up_to_date` | Plex already has it, or the file has no audio track. |
| `loudness_no_owners` | No Plex server with loudness on has the file in a chosen library. |
| `loudness_not_in_library` | Plex hasn't added the file yet. A retry job checks again. |
| `loudness_waiting` | Plex's database couldn't be written just then. A retry job checks again. |
| `loudness_skipped` | A trailer or other extra. |
| `loudness_left_to_job` | A paused job is analysing this file. Run the job again later if the file still needs it. |
| `skipped_file_not_found` | The file isn't on disk. A retry job checks a webhook's file again. |
| `skipped_source_gone` | A newer file replaced it, or an import webhook said it was deleted. No retry. |
| `failed` | A track couldn't be analysed or written (the reason names it). |
| `partly_failed` | One Plex server has the loudness and another failed. |

### Plex loudness endpoints

| Method | Path | Notes |
|---|---|---|
| POST | `/api/loudness/jobs` | Start a job. |

**Body:** `libraries` or `file_paths` (inside `MEDIA_ROOT`). With neither, every library loudness goes to.

| Optional field | Values |
|---|---|
| `priority` | 1-3 or `high`/`normal`/`low`. Default `low`. |
| `library_name` | The job title. |
| `scan_filters` | [Media filters](#per-job-media-filters). |
| `sort_by` | `default`, `newest`, `oldest` or `random`. Default `default`. |
| `redo_older` | Redo only files an earlier version of this app wrote. |

**Response:** `201` with the job. `400` for an invalid body, `503` when the config folder isn't writable.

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
| `voice_left_to_job` | A paused job is analysing this file. Run the job again later if the file still needs it. |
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
> Add a path mapping when your media server sees files at a different path than this container does. Without it, jobs
> report the files as not found.

Each server has its own list, in **Servers → Edit → Path mappings**:

| Field | API key | Meaning |
|---|---|---|
| Path on the server | `remote_prefix` | The folder the media server reports, for example `/data`. |
| Path in this app | `local_prefix` | The folder this app uses for the same files, for example `/mnt/data`. |
| Path on Apps (Sonarr, Radarr, Webhooks) | `webhook_prefixes` | Only when Sonarr, Radarr or Tdarr use another path than the media server. |

Add one row per root (for example one per disk). **Apply to all servers** replaces every other server's list with this
one, after asking. An empty list clears theirs.

### Set up a mapping

<a id="find-your-paths"></a>

1. Find the path on the server.
   - Plex: Settings → Libraries → Edit → Folders.
   - Emby and Jellyfin: Dashboard → Libraries → Edit → Folders.
2. Find the path in this app: look at your `-v` volume mounts.
3. Add a row with the two paths in **Servers → Edit → Path mappings**.

The variables `PLEX_VIDEOS_PATH_MAPPING` and `PLEX_LOCAL_VIDEOS_PATH_MAPPING` only apply on the first start.

### A server with several roots (for example mergerfs)

Say the server has `/data_disk1` and `/data_disk2`, and Sonarr and Radarr see `/data`:

1. Add one row for each server root.
2. Give each row the same **Path in this app**.
3. Put `/data` in **Path on Apps** on one of them.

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

Two groups use their own credential:

- Webhook receivers (`/api/webhooks/...`) take the webhook secret or the access token (see
  [Webhook endpoints](#webhook-endpoints)).
- Worker nodes use `/api/node-link/...` with a pairing code or their own key (see [Nodes endpoints](#nodes-endpoints)).

### Authentication

Send the access token in one of these headers:

```bash
curl -H "X-Auth-Token: YOUR_TOKEN" http://localhost:8080/api/jobs
curl -H "Authorization: Bearer YOUR_TOKEN" http://localhost:8080/api/jobs
```

Find your token in [Access token](getting-started.md#authentication-token), or set a fixed one with `WEB_AUTH_TOKEN`.
A wrong or missing token gets `401 {"error": "Authentication required"}`.

#### CSRF token for browser sessions

Scripts that send a token header can skip this. It applies to requests that use a signed-in browser session.

Such a request must send the CSRF token on every `POST`, `PUT`, `PATCH` and `DELETE`. Take the value of
`<meta name="csrf-token">` and send it as the `X-CSRFToken` header. This also applies with `AUTH_METHOD=external` or
`proxy`, and during setup.

A missing or stale token gets `400`:

```json
{"error": "This page's security token is missing or out of date. Reload the page and try again. Scripts: send the access token in an Authorization: Bearer or X-Auth-Token header instead."}
```

A session request that the browser marks as coming from another origin (`Sec-Fetch-Site` other than `same-origin` or
`none`) is refused even with a valid CSRF token.

#### Browser sessions

- A session lasts up to 7 days after its last visit.
- **Sign out** (`POST /logout`) ends this browser's session. Any copy of its cookie stops working as well.
- Changing the access token signs out every browser. A browser that restores a full backup stays signed in.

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
| POST | `/api/setup/workers` | Give each GPU that works a worker. Does nothing once setup is finished. |

#### POST /api/setup/preview-file-path

Checks one file against draft path mappings. Nothing is saved or started.

```json
{
  "path": "/server/media/Movies/Example.mkv",
  "path_mappings": [
    {"remote_prefix": "/server/media", "local_prefix": "/media", "webhook_prefixes": []}
  ]
}
```

- `path_mappings` is optional. `plex_prefix` is another name for `remote_prefix`.
- Windows drive and UNC source paths can be mapped.
- The result must stay within `MEDIA_ROOT`, symlinks included.
- Limits: 4,096 characters per path, 100 mapping rows, 100 webhook aliases per row, no `..` segments or NUL characters.

`200` returns `input_path`, `local_path`, `mapping_applied`, `exists`, `is_file` and `readable`. `readable` means read
access only. It doesn't check that the video is valid. A missing file is a valid result.

`400` with `error` means an invalid path or mapping, or a path outside `MEDIA_ROOT`.

#### GET /api/settings

Current settings. Secrets are masked as `"****"`.

| Group | Fields |
|---|---|
| Plex (from the first Plex server) | `plex_url`, `plex_token`, `plex_name`, `plex_verify_ssl`, `plex_config_folder`, `selected_libraries`, `path_mappings`, `exclude_paths` |
| Workers | `gpu_config`, `gpu_threads`, `cpu_threads`, `scan_workers`, `worker_groups`, `worker_groups_revision` |
| Processing | `thumbnail_interval`, `thumbnail_quality`, `tonemap_algorithm`, `routing_rules`, `frame_reuse`, `markers` |
| Logs, jobs and backups | `log_level`, `log_rotation_size`, `log_retention_count`, `job_history_days`, `auto_requeue_on_restart`, `requeue_max_age_minutes`, `loudness_nice_level`, `config_backup_keep`, `config_backup_max_age_days` |
| Webhooks | `webhook_enabled`, `webhook_delay`, `webhook_retry_count`, `webhook_retry_delay`, `webhook_secret`, `incoming_job_priority` |

Some fields have their own parts:

- `path_mappings` rows: `remote_prefix`, `local_prefix`, `webhook_prefixes`.
- `gpu_config` rows: `device`, `name`, `type`, `enabled`, `workers`, `ffmpeg_threads`.
- `frame_reuse`: `enabled`, `ttl_minutes`, `max_cache_disk_mb`.
- `incoming_job_priority`: `1` high, `2` normal, `3` low.

A worker group with one member also shows its `resource`, `device`, `count` and `job_types` at the group level
(read-only).

#### POST /api/settings

Send only the fields to change. A bad value returns `400` with `error` and saves nothing. The accepted keys are in
[Other processing settings](#other-processing-settings).

```json
{"thumbnail_interval": 10, "gpu_config": [{"device": "/dev/dri/renderD128", "ffmpeg_threads": 2}]}
```

It returns `{"success": true}`, plus these when they apply:

| Field | When |
|---|---|
| `warning` | For example, no workers are configured. |
| `cpu_workers_retiring` | After `cpu_threads`. |
| `plex_webhooks_reregistered` | After a new webhook secret. |

Worker counts:

- Set up workers with the [worker-groups API](#worker-group-endpoints).
- `cpu_threads`, `gpu_threads` and the `enabled` and `workers` fields of `gpu_config` change the one matching group
  member.
- They get `400` when several group members use that resource or device.
- In a group with several members, you can't set a count of zero or turn one device on or off this way (`400`). While
  the group is off, you can't change a count either.
- With zero workers, jobs wait. Saving worker counts never clears Pause all or the Pause schedule.

Libraries:

- `selected_libraries` turns previews on for the listed libraries on the first Plex server and off for the rest.
- List each by id, or as an object with the `id`, `name` and `type` from `POST /api/plex/libraries`.
- A Photo library that isn't saved yet needs its `type`. By id alone it stays off.

Intro & Credits:

- `markers` may be partial. `detect` merges key by key and `sources` by `id`.
- A `sources` list that names every source sets their order. Naming a source twice is a `400`.
- `api_key: "****"` keeps the stored TheIntroDB key and `""` clears it.

### Plex sign-in endpoints

| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/plex/auth/pin` | Create a sign-in PIN. Returns `id`, `code` and `auth_url`. |
| POST | `/api/plex/auth/pin/{id}` | Returns `{"authenticated": bool, "auth_token"}`. The token is `null` until you sign in. Nothing is saved. |
| GET | `/api/plex/servers` | The account's Plex servers, using the saved token or the `X-Plex-Token` header. `400` without a token. |
| POST | `/api/plex/libraries` | List a Plex server's libraries. Body `{"url", "token", "verify_ssl"}`, all optional. |
| POST | `/api/plex/test` | Test a connection. Body `{"url", "token", "verify_ssl"}`. Returns `{"success", "server_name", "error"}`. `server_name` is `null` when nobody has named the server. |

`libraries` and `test` use the saved values for anything you leave out. The saved token is only sent to the saved URL.
You get `400` when no URL or token is available.

`libraries` returns `{"libraries": [...]}`. Each has `id`, `name`, `type`, `agent`, `display_type` and `server_type`.
`server_id` and `server_name` are always `null` here.

Each entry from `servers` has `name`, `machine_id`, `host`, `port`, `ssl`, `uri`, `owned`, `local` and `connections`.
A connection has `uri`, `address`, `port`, `protocol`, `ssl`, `local` and `relay`.

### Worker group endpoints

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/worker-groups` | The saved groups and what their workers are doing. |
| PUT | `/api/worker-groups` | Replace all groups with `{"groups": [...], "revision": N}`. |
| POST | `/api/worker-groups/{id}/scale` | Exactly `{"delta": 1}`, `{"delta": -1}` or `{"enabled": bool}`. |
| POST | `/api/worker-groups/{id}/members/{member_id}/scale` | Exactly `{"delta": 1}` or `{"delta": -1}`. |

| Call | Status codes |
|---|---|
| `PUT` | `400` invalid configuration. `409` the `revision` is out of date: reload and resubmit. |
| Group `scale` | `404` unknown group. `409` for `delta` on a group with several members (use the member route). `400` bad action or limit. |
| Member `scale` | `404` unknown group or member. `409` disabled group. `400` outside 1-64 workers or past a limit. |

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

- A group sent with `resource`, `device`, `count` and `job_types` and no `members` is one member.
- If you send both, a group-level field that disagrees with the only member is a `400`.
- Scaling to zero disables the group and keeps its count. `enabled: true` restores it.
- A successful change returns the `GET` body plus `success: true`.
- A `warning` means the settings were saved but not applied to the running workers. Check the logs.

#### Worker group response fields

`GET` returns `groups`, `revision`, `timezone`, `timezone_label`, `limits`, `hardware`, `nodes`, `capacity`,
`warnings`, `processing_paused` and `pause_reasons`.

- `nodes` entries: `id`, `name`, `state`, `reason`, `cause`, `roles`, `devices`, `cpu_cores`.
- `capacity.groups` rows: `id`, `name`, `desired`, `target`, `available`, `busy`, `finishing`, `state`,
  `next_available_at`, `members`.
- `members` entries: `id`, `resource`, `device`, `node`, `node_name`, `reason`, the same counts and `state`.
- `capacity.current` and `capacity.peak` total this app's workers by CPU and GPU, now and at the weekly maximum.
  `nodes_current` and `nodes_peak` do the same for nodes.

| Count | Meaning |
|---|---|
| `desired` | The saved count. |
| `target` | The count with current hours and hardware. |
| `available` | Zero during Pause all. |

`state` is `active`, `disabled`, `off_hours`, `hardware_unavailable`, `node_unavailable` or `draining`.

Each entry in `warnings` has a `code`:

- `hardware_unavailable`
- `node_unavailable`
- `no_eligible_workers`: no group can run a job type outside the Pause schedule.

### Nodes endpoints

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/nodes` | Every `NODE_ROW`, plus `app_version`, `app_commit`, `app_released` and `this_app` (this app's `gpus`, `cpu`, `workers` and `running`). `app_released` is `false` when the app runs a dev build. |
| POST | `/api/nodes/probe` | `{"url", "key"}`. Reports what answers there and saves nothing. |
| POST | `/api/nodes` | Add a node (the [`nodes`](#nodes) fields). `201` with its row. |
| PUT | `/api/nodes/{id}` | Change `name`, `url`, `key`, `enabled` or `path_mappings`. |
| DELETE | `/api/nodes/{id}` | Remove it and take it out of its worker groups. |
| POST | `/api/nodes/pairing` | Make a one-time code, for a new node or for `{"node_id"}`. `201`. |
| GET | `/api/nodes/pairing/{id}` | What became of a code. |
| POST | `/api/nodes/check` | Check every enabled node in the background. `202`; rows show `checking` until done. |
| POST | `/api/nodes/{id}/check` | Check one node the same way. |
| POST | `/api/nodes/{id}/update` | Ask a node to update itself to this app's version. No body. `202` with its row. |
| POST | `/api/nodes/{id}/rescan-gpus` | Detect its GPUs again. Returns the row. `502` if it can't be asked. |
| POST | `/api/nodes/{id}/test-access` | Ask the node to find files from each enabled library. |
| GET | `/api/nodes/{id}/suggested-mappings` | Suggested `path_mappings`, one per library folder. |
| GET | `/api/nodes/{id}/health` | Its Setup Health. |
| GET | `/api/nodes/{id}/log` | `{"lines": [{time, level, message}]}`, oldest first. |

An unknown `id` is `404`.

#### Add, change or remove a node

- `probe` also takes `id`, to reuse a saved key sent as `****`.
- `POST /api/nodes` gets `400` for a bad field and `409` if the node is already added.
- On `PUT`, a missing `key`, or `****`, keeps the saved key.
- A node that calls the app takes no `url` or `key` (`400`).
- With `edit_tag`, `PUT` gets `409` if the node changed since you read it. `409` also means another saved node is at the
  new address.
- `DELETE` also removes a worker group that has no other device. It gets `409` with `used_by` while a Plex server uses
  the node, and returns `warning` when the workers couldn't be refreshed.

#### Update a node from the API

`POST /api/nodes/{id}/update` gets `409` when:

- the node's row has no `update`: it can't update itself
- the node needs no update, or is already updating
- the app is older than the node
- the app's build isn't published

It gets `502` when the node is paused, offline, still being checked, refusing the key or added twice, or when the request
to it fails.

`app_commit` in `GET /api/nodes` is 40 hex digits, or empty when the app doesn't know its full commit.

#### Node pairing, access test and log

`POST /api/nodes/pairing` returns `id`, `code`, `expires_at`, `version`, `released`, `commit`, `puid` and `pgid`.
`commit` is empty when the app doesn't know its full commit.

`GET /api/nodes/pairing/{id}` returns `state` (`waiting`, `refused`, `connected` or `expired`), `kind`, `message`,
`node_id`, `name`, `gpu` and `was_here`.

`test-access` uses the node's saved `path_mappings`, or the ones you post. Each library has an `outcome`: `ok`,
`failed`, `unreadable`, `unmapped`, `empty` or `skipped`. `502` if the node can't be asked.

`log` takes `?lines=` 1-2000 (default 200). `502` if the log can't be read.

#### NODE_ROW fields

A `NODE_ROW` never holds the key.

| Field | Meaning |
|---|---|
| `id`, `name`, `url`, `version`, `roles`, `platform`, `gpus`, `cpu`, `path_mappings`, `edit_tag` | The node and its hardware. |
| `connects` | `node` for one that calls the app, `address` for one the app calls. |
| `last_called` | When it last called, in seconds since the epoch, or `null`. |
| `enabled` | `false` for a paused node. |
| `state`, `reason`, `busy`, `last_seen`, `checking` | Its current status. |
| `cause` | Why an offline node is offline, or why a node needs an update (`app_behind`, `updating`). Empty otherwise. |
| `update` | `{"state", "version", "message"}`, or `null` for a node that can't update itself. |
| `used_by` | `{"groups", "servers"}`. A group's `only_node` is `true` when all its devices are on this node. |
| `to_fix` | `{"must_fix", "recommended"}`. |
| `workers` | A `{"device", "count"}` for each GPU with workers and for the CPU (`device` is `null`). |
| `running` | The files its workers hold, each `{"title", "kind", "percent", "device", "on_cpu"}`. |

`on_cpu` is `true` while a GPU worker does its file on the CPU, because its GPU couldn't. The `state` in `update` is
empty, `waiting`, `downloading`, `installing` or `failed`.

#### Endpoints a worker node calls

These are for a worker node that calls the app. The access token doesn't open them.

| Method | Endpoint | What the node does |
|---|---|---|
| POST | `/api/node-link/pair` | Trades the code from **Add node** for its own key. No sign-in. |
| POST | `/api/node-link/next` | Asks for work. The app holds the request for up to 10 seconds. |
| POST | `/api/node-link/answer/{message_id}` | Sends an answer back, in pieces. |
| POST | `/api/node-link/bye` | Says it is stopping. |
| POST | `/api/node-link/enabled` | `{"link", "enabled"}` pauses (`false`) or resumes its own node. Answers `{"enabled"}`. |

All but `pair` need `Authorization: Bearer <key>` and `X-MPG-Link-Node: <node id>`.

### Processing state (Pause all)

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/processing/state` | `{"paused": bool, "reasons": ["manual", "quiet_hours"]}`. Pause all survives restarts. |
| POST | `/api/processing/pause` | Turn Pause all on. Returns `{"paused": true}`. |
| POST | `/api/processing/resume` | Turn Pause all off. Returns `paused` and `reasons`. |

The Pause schedule can still hold processing after `resume`.

### Jobs endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/jobs` | List jobs (filtered, paged). |
| POST | `/api/jobs` | Create a library job. |
| GET | `/api/jobs/{id}` | Job details. |
| GET | `/api/jobs/{id}/attempts` | Attempts of a retrying job. |
| GET | `/api/jobs/{id}/file-list` | The job's first files. `?limit=` default 10, max 50. |
| POST | `/api/jobs/{id}/cancel` | Cancel the job. A finished job is returned unchanged. |
| POST | `/api/jobs/{id}/pause` | Pause one pending or running job. Doesn't change Pause all. |
| POST | `/api/jobs/{id}/resume` | Remove this job's pause. Returns the job plus `processing_paused`. |
| POST | `/api/jobs/{id}/priority` | Body `{"priority"}`: `high`, `normal` or `low`, or `1`, `2` or `3`. |
| POST | `/api/jobs/{id}/retry-now` | Skip the retry countdown. Returns `{"fired", "job_id", "retry_job_id"}`. |
| DELETE | `/api/jobs/{id}` | Delete a job. `404` if unknown or running. |

`file-list` returns `{"files": [{"title", "name", "path"}], "total": N}`.

An unknown job id is `404`. Priority `1` is high, `2` normal, `3` low. Jobs wait by priority, then creation time.

| Call | Status codes |
|---|---|
| `pause` | `409` for a finished job, one you already paused, or one waiting on its retries. |
| `resume` | `409` for a finished job, one that isn't paused, or one paused only by a schedule's stop time that will still resume it. |
| `priority` | `400` for a missing or unknown value. |
| `retry-now` | `400` if the job isn't retrying. `409` if no retry is waiting. |

#### GET /api/jobs

| Parameter | Meaning |
|---|---|
| `page` | Default `1`. `0` returns all jobs. |
| `per_page` | Default `50`, maximum `200`. |
| `status` | One of the values below. Anything else is a `400`. |
| `q` | Case-insensitive search of job, library, source and server names. |
| `kind` | `previews`, `intro_credits`, `loudness` or `voice`. Anything else is a `400`. |
| `server_id` | Jobs started on, publishing to, or touching that server's libraries. |
| `library_server_id` and `library_id` | One server and library. Send both or neither. |
| `include_retry_attempts` | `1` lists each retry attempt separately. |

| `status` value | Jobs listed |
|---|---|
| `all` | Every job. |
| `active` | Pending or running, including paused and retrying. |
| `pending`, `running`, `completed`, `failed`, `cancelled` | Jobs with that status. |
| `paused` | Jobs paused on their own. |
| `chapter_warnings` | Finished preview jobs with chapter problems. |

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

| Field | Meaning |
|---|---|
| `library_ids`, `library_names` | Lists. |
| `libraries` | `{"server_id", "library_id"}` pairs. |
| `server_id` | Publish only there. |
| `priority` | `high`, `normal`, `low` or `1`-`3`. Default normal. |
| `config` | The keys below. Other keys are dropped. |

`libraries` picked on several servers make one job, and a shared file is processed once.

`config` takes:

- `force_generate` or `regenerate_thumbnails`
- `sort_by`
- `selected_libraries`, `selected_library_ids`
- `redo_older`: a list of `previews` and `chapter_thumbnails`. Only what an earlier version of this app made is redone.
- the [media filters](#per-job-media-filters)

`201` with the job. `400` for an invalid filter, priority, server or library name. `503` when the config folder isn't
writable.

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
| POST | `/api/schedules/{id}/run` | Run now. Returns `{"success": true, "paused": bool}`. |
| POST | `/api/schedules/{id}/enable` and `/api/schedules/{id}/disable` | Returns the schedule. |
| GET | `/api/schedules/builtin` | The built-in daily jobs. |
| PUT | `/api/schedules/builtin/{id}` | Change `time` (`HH:MM`), `enabled` or, for `library_health`, `catch_up`. |
| POST | `/api/schedules/builtin/{id}/run` | Run a built-in job now. |
| POST | `/api/schedules/recover_from_backup` | Restore `schedules.json` from its newest backup. |

An unknown id is `404`. A change gets `503` when the config folder isn't writable.

On `run`, `paused: true` means the job waits for processing to resume. To run a Recently added scan now, call `run` on
its schedule.

#### Built-in jobs and schedule recovery

`GET /api/schedules/builtin` returns `{"jobs": [...]}`. Each job has `id`, `name`, `enabled`, `time` and `next_run`.

| Job | Extra fields |
|---|---|
| `library_health` | `catch_up`, `catch_up_max_files` (500) |
| `check_servers` | `intro_credits_on` |

- `PUT` gets `400` for a bad value or field.
- `run` returns `{"ok": true}`. For `check_servers` it adds `job_id` and `reused`.
- `run` gets `409` when a Library Health check is already running, or when Intro & Credits is off on every server.
- `recover_from_backup` returns `{"status": "ok"}`, or `409` with `status` (`no_backup`, `write_failed`) and `error`.

#### POST /api/schedules

| Field | Meaning |
|---|---|
| `name` | Required. |
| `cron_expression` or `interval_minutes` | One is required. |
| `library_id` or `library_ids`, `library_name` | The libraries. |
| `server_id` | Pin to one server. `""` on a `PUT` clears it. |
| `enabled` | Default `true`. |
| `priority` | `1`, `2`, `3`, `high`, `normal` or `low`. |
| `stop_time` | `HH:MM`, container time. Cron schedules only. |
| `config` | Below. Other keys are dropped. |

`400` for an invalid value.

With no `priority` on `POST`:

- A Recently added scan follows `incoming_job_priority`.
- A full library schedule runs Previews at Normal and the other kinds at Low.

On `PUT`, leaving `priority` out keeps it and `null` clears it.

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

#### Schedule config keys

`job_kinds` is a non-empty list of `previews`, `intro_credits`, `loudness` and `voice`. If you leave it out, a Recently
added schedule runs all four and any other runs `["previews"]`.

`job_type` is one of:

- `full_library` (default): one job per kind over the schedule's libraries. Previews does the items missing previews.
- `recently_added`: one Recently added scan of items added in the last `lookback_hours`.

For `full_library`:

- It accepts the [media filters](#per-job-media-filters).
- `libraries` (`[{"server_id", "library_id"}]`) picks exact libraries, over several servers if needed.
- A kind is skipped while its earlier job from this schedule is pending or running.

For `recently_added`:

- `lookback_hours` is 1 to 720 (default 1). Values outside that are moved to the nearest limit.
- `library_id: null` scans the libraries selected in Settings, or all supported ones.
- Previews run only if listed. The other kinds run as follow-up jobs for the files found.

`config` also takes `sort_by`, `force_generate`, `redo_older`, `server_id`, `selected_libraries` and
`selected_library_ids`.

#### Stop time and pauses

- At `stop_time` the schedule's jobs and their retries pause.
- The next start, or **Run now**, resumes them and creates no new jobs that time. You can't resume them by hand before
  then.
- If you delete, turn off or change the schedule so it won't resume them, they stay paused until you resume them.
- Timed starts during Pause all or the Pause schedule are skipped, with no catch-up.

### System endpoints

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| GET | `/api/health` | No | Health check. |
| GET | `/api/system/status` | Yes | `gpus`, `gpu_check_unfinished`, `gpu_check_error`, `running_job`, `pending_jobs`. |
| GET | `/api/system/config` | Yes | Current configuration. |
| POST | `/api/system/star-card/answered` | Yes | Hides the Dashboard's GitHub star card for good. |
| GET | `/api/libraries` | Yes | Enabled libraries of every enabled server, or of `?server_id=`. |

#### Library list fields

Each library has `id`, `name`, `type` (`movie`, `show`, `photo` or empty), `agent`, `display_type`, `scan_note` (why a
scan finds nothing), `server_id`, `server_name` and `server_type`.

A server that can't be listed is in `errors`. With `?server_id=` it is a `502` instead. `url` or `token` in the query is
a `400`.

### Multi-media-server endpoints

Per-server details are in [Multi-server](multi-server.md). An unknown server is `404`. Routes that contact a saved
server answer `409` when it is disabled.

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/servers` | `{"servers": [...]}`, secrets redacted. |
| POST | `/api/servers` | Add a server. `201`; `409` if the `id` exists. |
| GET | `/api/servers/{id}` | One server. `library_notes` says why a library can't be scanned. |
| PUT, PATCH | `/api/servers/{id}` | Partial update. |
| DELETE | `/api/servers/{id}` | Remove it. Returns `{"deleted": id}`. |
| POST | `/api/servers/test-connection` | Test an unsaved server. |
| POST | `/api/servers/{id}/refresh-libraries` | Fetch the libraries again. |
| POST | `/api/servers/auth/emby/password` | `{"url", "username", "password"}` for an Emby token. |
| POST | `/api/servers/auth/jellyfin/password` | The same for Jellyfin. |
| POST | `/api/servers/auth/jellyfin/quick-connect/initiate` | `{"url"}`. Returns `code` and `secret`. |
| POST | `/api/servers/auth/jellyfin/quick-connect/poll` | `{"url", "secret"}`. Returns `authenticated`. |
| POST | `/api/servers/auth/jellyfin/quick-connect/exchange` | `{"url", "secret"}` for a token. |
| GET | `/api/servers/{id}/health-check` | Audit the server's settings. |
| POST | `/api/servers/{id}/health-check/apply` | Change those settings. |
| GET | `/api/servers/{id}/previews-readiness` | The [Setup Health](guides/previews-readiness.md) checks. |
| POST | `/api/servers/{id}/install-plugin` | Jellyfin and Emby. Install Media Preview Bridge and restart the server. |
| POST | `/api/servers/{id}/uninstall-plugin` | Jellyfin only. Remove the plugin and restart. |
| POST | `/api/servers/{id}/plex-library-markers` | Plex only. Turn on a library's intro/credits marker settings. |
| POST | `/api/servers/{id}/plex-marker-detection` | Plex only. Set server-wide detection to Never. |
| POST | `/api/servers/{id}/plex-scheduled-jobs` | Plex only. Let new previews show without waiting for Plex's maintenance window. |
| POST | `/api/servers/{id}/plex-loudness-analysis` | Plex only. Set Plex's loudness analysis to Never in every library, music included. |
| POST | `/api/servers/{id}/plex-voice-activity` | Plex only. Set **Generate voice activity data** to Never. |
| POST | `/api/servers/{id}/plex-voice-library-activity` | Plex only. Turn voice activity off in this app's libraries. |
| POST | `/api/servers/{id}/plex-loudness-library-analysis` | Plex only. Turn Plex's loudness analysis off in this app's libraries. |
| POST | `/api/servers/{id}/previews-readiness/dismiss` and `/undismiss` | Hide or show a recommended check. Body `{"check_id"}`. |
| GET | `/api/bif/trickplay/frame` | One thumbnail JPEG from a trickplay tile sheet. Needs `?server_id=` and `sheets_dir=`. `index=` counts from 0 (default). `tile_width=` and `tile_height=` default to 10. |

#### Add, update and test a server

`POST /api/servers` needs `type`, `name` and `url`. `id`, `auth`, `libraries`, `path_mappings` and `output` are
optional. It doesn't check that the server is reachable.

`PUT` and `PATCH`:

- Redacted secrets are kept. A new scheme, host or port needs them again.
- A partial `markers` merges, and a key sent as `null` wins.
- `"markers": null` resets it with Intro & Credits off.

`test-connection` answers `200` with `ok`, `server_id`, `server_name`, `version`, `message`, and `error` on failure.
`400` for a bad body.

`refresh-libraries` returns `server_id`, `libraries`, `count` and `new_libraries_off`. `502` when the server can't list
them.

`plex-scheduled-jobs` gets `409` when no Plex job waits on a maintenance window. `plex-loudness-analysis` keeps existing
measurements.

#### Audit and fix server settings

`health-check` returns `vendor`, `issues`, `issue_count` and `fixable_count`. An issue has `flag`, `label`, `severity`,
`current`, `recommended`, `rationale`, `library_id`, `library_name` and `fixable`. `502` if the settings can't be read.

`health-check/apply` takes one of these bodies:

| Body | Effect |
|---|---|
| `{}` | Fixes every issue the health check reports. |
| `{"flags": [...]}` | Fixes those flags. |
| `{"set": [{"flag", "value": bool, "library_ids"}]}` | Sets those values. |

Without `library_ids`, `vendor-extraction` leaves out
[libraries with Previews off](guides/previews-readiness.md#previews-off). On Emby and Jellyfin, so do all three bodies.

A change that deletes previews also needs `confirm: {flag: phrase}`. It returns `ok`, `results` (keyed
`<library_id>:<flag>`) and `error`. `400` for a bad body, `502` if the server fails. When only some settings couldn't be
changed, it answers `200` with `ok: false`, so check `ok`.

#### Setup Health and plugin responses

`previews-readiness` returns this shape:

```text
{vendor, overall_ok, sections: [
  {id, title, ok, severity, checks: [
    {id, label, tooltip, ok, severity, current, recommended, actions: {enable?, disable?}, reason, meta}
  ]}
]}
```

A check may also have `informational`, `dismissed`, `optional_action` (a name in `actions`) and `optional_label`. A
check that fails to run answers `502`.

`install-plugin` returns `ok`, `steps` (`step`, `ok`, `detail`) and `error`. For Emby it can return `manual: true`,
which means you install the DLL by hand.

#### Plex marker, loudness and voice fixes

| Route | Body |
|---|---|
| `plex-library-markers` | `{"library_id", "prefs": [...]}` (`enableIntroMarkerGeneration`, `enableCreditsMarkerGeneration`) |
| `plex-marker-detection` | `{"types": ["intro", "credits"]}` |
| The two `...-library-...` routes | `{"library_ids": [...]}` |

These fix routes return `ok` and `error`. Check `ok` even on `200`, because Plex can refuse the change. `400` means bad
input or a non-Plex server.

The loudness and voice activity routes also need:

- the feature on (`400` if not)
- selected libraries (`409`)
- CPU worker hours outside the Pause schedule (`409`)
- a passing check that this app can write to Plex (`409`)

A `library_ids` entry outside this app's libraries is a `400`.

#### Sign in to Emby or Jellyfin from a script

The password routes and `exchange` return `ok`, `access_token`, `user_id`, `server_id`, `server_name` and `message`. A
refused sign-in is `200` with `ok: false`. All the sign-in routes also take `verify_ssl`. Quick Connect must be turned
on in Jellyfin.

Put the token in the `auth` block of `POST /api/servers`, with `method` set to `password` or `quick_connect`. Or skip
signing in and use an API key:

```json
{"method": "api_key", "api_key": "..."}
```

### Inspector endpoints

The [Inspector](guides.md#inspector) page (`/inspector`) also uses `GET /api/media/search`, `GET /api/markers/item`,
`GET /api/bif/frame` and `GET /api/bif/trickplay/frame`.

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/inspector/status` | Preview and Intro & Credits state for search rows. |
| POST | `/api/inspector/show` | A show's seasons and episodes. |
| GET | `/api/inspector/file?path=...` | One file's previews, loudness, voice activity, job and versions. |
| GET | `/api/inspector/frames?path=...&start_ms=...&count=...&width=...` | Frames one second apart, read from the video. |
| POST | `/api/inspector/delete-preview` | Delete the previews this app made for a file, on every server. |

#### POST /api/inspector/delete-preview

Body `{"path"}`. Returns `results`, one per server, with `server_id`, `server_name`, `server_type`, `status` and
`message`.

| `status` | Meaning |
|---|---|
| `deleted` | Deleted. |
| `none` | Nothing to delete. |
| `left` | Kept, because it isn't provably this app's. |
| `failed` | Couldn't delete it. |

`400` when the path isn't a file in a server library, or the file is gone. `409` while a job has the file.

#### POST /api/inspector/status

Body `{"paths": [...]}` with at most 30 local file paths. Returns `{"items": {"<path>": {...}}}`. A path that isn't
a file in a server library, or whose file is gone, is `{"in_library": false}`. Others look like this:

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

Body `{"paths": [...]}` with a show's folders, at most 10. Specials come last. `400` when no path is a folder in a
library.

```text
{"seasons": [
  {"season": 1, "label": "Season 1", "episodes": [
    {"path", "code": "E01", "episode": 1, "markers": {"state", "label"}}
  ]}
]}
```

#### GET /api/inspector/file

Returns `canonical_path`, `exists`, `in_library`, `known`, `title`, `kind` and `quality`. `exists` is `false` when the
file is gone from disk, and `null` when the path is not in a library and unknown to this app.

A file that exists in a library also has:

| Field | Meaning |
|---|---|
| `duration_ms` | Stored duration, else thumbnails × interval. |
| `previews` | One row per server holding the file. |
| `preview` | The row the thumbnails are drawn from, with a corrected `interval_ms`. |
| `versions` | `[{path, label, current}]` when a server keeps several versions. |
| `job` | The pending or running job (`id`, `kind`, `status`, `name`, `percent`), or `null`. |
| `loudness` | Plex loudness measurements per server, even with loudness off here. |
| `voice` | One row per Plex server with the file. |

`400` when `path` isn't an absolute path in the media folder.

#### Preview, loudness and voice rows

Every row has `server_id`, `server_name` and `server_type`. Each server is given 8 seconds.

A `previews` row also has `kind` (`bif` or `trickplay`), `path`, `exists`, `note`, `error` and `versions`. If the preview
exists, it adds `frame_count`, `interval_ms`, `file_size` and `created_at`. Trickplay adds `tile_width`, `tile_height`
and `sheets_dir`.

A `loudness` row also has `enabled` (the library switch), `source`, `source_note`, `state`, `note` and `streams`.
`state` is `available`, `not_analysed`, `partial`, `unavailable` or `unsupported`.

A stream has `item_id`, `part_id`, `part_file`, `stream_id`, `index`, `codec`, `language`, `channels`, `title`,
`default`, `state`, `note`, `analysis_version`, `normalization_available`, `integrated_lufs`, `true_peak_dbtp`,
`lra_lu`, `threshold_lufs` and `gain_offset_db`. Measurements are numbers, `null`, or `"-inf"`/`"inf"` for silence and
very short tracks. `available` doesn't prove Plex has measured a replacement file of the same size and path.

A `voice` row also has `enabled`, `state` (`ok`, `unavailable`), `note`, `database_note` and `parts`.

- A part has `item_id`, `part_id`, `part_file`, `has_voice_activity`, `subtitles` and `database`.
- `subtitles` lists external ones: `stream_id`, `language`, `can_auto_sync`.
- `database` is `null` if unreadable. Otherwise it has `mark`, `mark_done`, `blob_present`, `track` (`index`,
  `language`, `why`) and `written_by_app` (`{version}` or `null`).

#### GET /api/inspector/frames

| Parameter | Value |
|---|---|
| `path` | Required. |
| `start_ms` | Default 0. |
| `count` | 1-14, default 7. |
| `width` | 160, 240, 320 or 480. Default 320. |

Returns `{"path", "start_ms", "step_ms": 1000, "frames": [{"t_ms", "src"}]}`. `src` is a JPEG data URI.

The file must be a video in a server library that this app or a server knows. Nothing is written next to the media. At
most two reads run at once, each up to 30 seconds. HDR10 and HLG use your tone-mapping setting.

| Status | Cause |
|---|---|
| `400` | Bad query or path. |
| `404` | Unknown file. |
| `502` | A server can't be asked, or FFmpeg can't read the file. |
| `503` | Busy. Retry. |

### Webhook endpoints

Each call that delivers a webhook needs the `webhook_secret` or the access token, and no CSRF token. Send it in one of
these:

- the `X-Auth-Token` header
- `Authorization: Bearer`
- the HTTP Basic password
- `?token=` in the URL

The webhook history and the `/api/settings/...` routes below need the access token in a header, or a signed-in browser.
The webhook secret doesn't work there.

`POST /api/webhooks/incoming` works for every sender. Use `POST /api/webhooks/server/{server_id}` when two servers
share a path, or to publish to one server only. See
[Webhook configuration](multi-server.md#webhook-configuration-per-vendor) for each server type.

| Routes | Extra option |
|---|---|
| `/radarr`, `/sonarr`, `/sportarr`, `/custom` | `?server_id=` publishes to one server. |
| `/incoming`, `/server/{server_id}` | `regenerate` (body field or query, `true`) remakes an existing preview. |

#### Webhook delay parameter

`POST /api/webhooks/radarr`, `/sonarr`, `/sportarr`, `/custom`, `/plex`, `/incoming` and `/server/{server_id}` accept
`?delay=<seconds>`. It is a whole number from 1 to 3600, otherwise `400`. The default is the `webhook_delay` setting.

| Routes | How the wait works |
|---|---|
| `/radarr`, `/sonarr`, `/sportarr`, `/custom`, `/plex` | Files are batched into one job. |
| `/incoming`, `/server/{server_id}` | Each file gets its own job and wait. A Plex show or season is one job. |

In a batch, each new file restarts the wait with its delay. The batch never waits longer than 600 seconds from the first
file, or the longest delay if that is more. Later files start a new batch.

Waits survive a restart while **Restart recovery** is on. **Start now** skips one.

#### POST /api/webhooks/incoming

Reads Plex, Emby, Jellyfin, Sonarr, Radarr or `{"path": "..."}` bodies. It sends each file to every server that owns it.
An Emby or Jellyfin event goes to the sender only.

`202` with `status: "queued"`, `kind`, `canonical_path`, `job_id` and `message`. Several files return `jobs` plus
`version_count` or `file_count`. `canonical_path` is left out when the body gives an item's id and no path.

| Result | Meaning |
|---|---|
| `status: "ignored_duplicate"` | A repeat. |
| `status: "ignored"` | Not acted on, for example with webhooks turned off. |
| `400` | Unrecognised payload. |
| `413` | Body above 1 MiB. |

#### POST /api/webhooks/server/{server_id}

Like `/incoming`, for one server only. `404` for an unknown server. A disabled one answers `202` `ignored`.

#### POST /api/webhooks/radarr

```json
{"eventType": "Download", "movie": {"title": "Inception", "folderPath": "/movies/Inception (2010)"},
 "movieFile": {"relativePath": "Inception (2010).mkv"}}
```

`202` `{"success": true, "message": "Job created for 'Inception'"}`. `200` when nothing is queued. `400` for a body
that isn't JSON. `{"eventType": "Test"}` returns `200`.

#### POST /api/webhooks/sonarr

Same responses as Radarr.

```json
{"eventType": "Download", "series": {"title": "Breaking Bad", "path": "/tv/Breaking Bad"},
 "episodeFile": {"relativePath": "Season 01/S01E01.mkv"}}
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

Plex's own webhook (needs Plex Pass). It takes `multipart/form-data` with a JSON `payload` part.

- Only `library.new` queues work. Other events return `200`.
- The work goes to the server that sent it, when that can be told. Use `/incoming` for every server.
- `400` for an unreadable payload or a missing `Metadata.ratingKey`.
- File paths come from `Metadata.Media[].Part[].file`, else from Plex by `ratingKey`.

> [!IMPORTANT]
> Plex sends no library events while push notifications are off. Turn on **Enable mobile push notifications** in Plex
> Web → Settings → General. See [Auto-trigger from Plex](guides.md#auto-trigger-from-plex-no-sonarrradarr).

#### POST /api/settings/plex_webhook/register

```json
{"server_id": "plex-household", "public_url": "http://your-host:8080"}
```

Both fields are optional. The defaults are the first Plex server, and the saved public URL or this request's address.
Only the scheme and host of `public_url` are used.

It registers `/api/webhooks/server/{server_id}` with that server's plex.tv account and replaces this server's earlier
entries. An `/api/webhooks/incoming` entry you added on the same host stays and gets the secret. A saved
`/api/webhooks/incoming` address keeps its path. The URL gets the webhook secret, which is created if there is none.

`200` with `success`, `server_id`, `registered_in_plex` and `public_url`.

| Status | `reason` |
|---|---|
| `400` | `missing_token`, `missing_url` |
| `403` | `plex_pass_required` |
| `404` | `server_not_found` |
| `502` | plex.tv failed |

#### POST /api/settings/plex_webhook/unregister

Optional `server_id`. Removes this server's webhook from plex.tv and returns `registered_in_plex: false`. An
`/api/webhooks/incoming` entry you added by hand at another address stays. `502` if plex.tv fails.

#### GET /api/settings/plex_webhook/status

Optional `?server_id=`. Returns `server_id`, `server_name`, `registered_in_plex`, `public_url`, `default_url`,
`has_plex_pass`, `error`, `error_reason` and `warning`.

#### GET /api/settings/emby_webhook/info and GET /api/settings/jellyfin_webhook/info

What to enter in Emby's or Jellyfin's webhook setup. Needs `?server_id=`. `400` without it or for another server type,
`404` for an unknown server.

Returns `vendor`, `server_id`, `server_name`, `webhook_url`, `auth_header_name`, `webhook_secret_set`, `plugin`
(instructions) and `contact` (the last request received). It never returns the secret.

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

## Live update events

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

The `/logs` namespace sends `log_message` events. It starts at the `log_level` setting. To change the minimum level,
send `set_level` with `{"level": "INFO"}` (`DEBUG` to `CRITICAL`).

---

## Other endpoints

These need the access token unless marked "No token needed".

### Auth & token management

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/auth/status` | `authenticated` and `auth_method`. No token needed. |
| POST | `/api/auth/login` | Sign a browser in with `{"token": "..."}` and the CSRF token. No token needed. |
| POST | `/api/auth/logout` | End this session. No token needed. |
| POST | `/logout` | The nav's **Sign out** (needs the CSRF token). `GET /logout` only asks "Sign out?". |
| POST | `/api/token/regenerate` | New random token, returned once in `token`. Signs every browser out. |
| POST | `/api/token/set` | Body `{"token", "confirm_token"}`, at least 8 characters. Signs every browser out. |

| Call | Response |
|---|---|
| `login` | `{"success": true}`, or `401` `Invalid access token`. |
| `regenerate` | `409` when `WEB_AUTH_TOKEN` is set. `500` if the token can't be saved. |
| `set` | The masked token. `400` for a bad value, `409` when `WEB_AUTH_TOKEN` is set. |

### Jobs (beyond [Jobs endpoints](#jobs-endpoints))

| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/jobs/manual` | **Process a file or folder.** |
| GET | `/api/media/search` | Search your servers by title. |
| POST | `/api/jobs/{id}/reprocess` | Run a finished job again (`201`). |
| POST | `/api/jobs/{id}/fire-webhook-now` | Skip a webhook job's wait. `202`, or `404` when none is waiting. |
| POST | `/api/jobs/chapter-warnings/dismiss` | Hide the chapter-problem banner for current jobs. Returns `{"dismissed": n}`. |
| GET | `/api/jobs/{id}/logs` | `?offset=&limit=` (max 5000) or `?last=N`. |
| GET | `/api/jobs/{id}/files` | Per-file outcomes. |
| POST | `/api/jobs/cancel-bulk` | `{"job_ids": [...]}`, 1 to 500. |
| POST | `/api/jobs/clear` | Delete finished jobs. |
| GET | `/api/jobs/stats` | `total`, `pending`, `running`, `completed`, `failed`, `cancelled`. |
| GET | `/api/jobs/workers` | One row per worker. |
| POST | `/api/workers/add` and `/api/workers/remove` | Add or remove workers in a saved group. |
| POST | `/api/jobs/{id}/workers/add` and `/api/jobs/{id}/workers/remove` | The same, only while that job runs (`400` otherwise). |

#### Process a file or folder

Body of `POST /api/jobs/manual`: `{"file_paths": [...], "force_regenerate", "priority", "server_id", "redo_older"}`.
Only `file_paths` is required.

- Paths must be inside `MEDIA_ROOT`. Folders expand to their videos.
- `redo_older` is a list of `previews` and `chapter_thumbnails`. Only what an earlier version of this app made is redone.
- `201` with the job. `400` for a bad path or server.

#### Search and run again

`GET /api/media/search` takes `?q=` (2 characters or more) and optional `?server_id=`. It returns up to 25 `results`.
Each has `kind` (`show`, `movie`, `episode`, `clip`), `title`, `year`, `paths`, `child_count` and `servers`.

`reprocess` turns Pause all off. The Pause schedule still applies. `409` while the job is pending or running. A Check
servers job answers `202` `{"job_id", "already_queued"}`.

#### Job files, bulk actions and workers

`/api/jobs/{id}/files`:

- Takes `?page=&per_page=` (max 500), `?outcome=` and `?search=`.
- `?view=requested` lists the selected paths instead.
- Holds 5000 rows per outcome. Past that, `list_truncated` and `truncated_outcomes` are set, and `processed_total` still
  counts all.

`cancel-bulk` returns `cancelled` and `skipped` (`id`, `reason`: `not_found`, `not_active (<status>)`).

`clear` takes `{"statuses": [...]}` (default all finished) or `{"job_ids": [...]}`, not both. It returns `cleared`. With
`job_ids` it also returns `removed` and `skipped` (`not_found`, `not_finished (<status>)`, `retry_in_progress`).

A `/api/jobs/workers` row includes `worker_type`, `status`, `current_title`, `current_file`, `progress_percent`,
`group_id`, `group_name`, `group_resource`, `device`, `retiring`, `job_id`, `job_kind`, `paused`, `node`
(`{"id", "name"}` or `null`), `node_state` and `node_cause`.

The `workers/add` and `workers/remove` routes take `{"worker_type": "CPU"|"GPU", "count": N, "group_id", "member_id"}`.
`worker_type` defaults to `CPU` and `count` to 1. They get `409` unless exactly one group member matches. Busy workers
finish their file first.

### Library Health

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/library-health` | The cached check results. |
| POST | `/api/library-health/check` | Check every server. `202` `{"started", "progress"}`. |
| POST | `/api/library-health/cancel` | Stop the check. `{"cancelled": bool}`. |
| GET | `/api/library-health/files` | A library's to-do files. |
| POST | `/api/library-health/plex-reread` | Have Plex re-read items whose previews aren't showing. `{"server_id"}`. `202`. |
| POST | `/api/library-health/chapters-job` | Make a library's missing chapter thumbnails. `{"server_id", "library_id"}`. |

`GET /api/library-health` returns `servers`, `servers_configured`, `running`, `last_error`, `next_nightly_at`,
`nightly_enabled` and `path_job_limit`. Every cell in `servers` has `older`, and `intro` and `credits` cells have
`redo_running`.

`started` is `false` when a check is already running.

`files` needs `server_id`, `library_id` and `feature` (`previews`, `chapters`, `loudness`, `voice`, `intro`,
`credits`). Optional: `q` (200 characters), `offset`, `limit` (default 100, max 500), `not_showing` (`1`, `0`). It
returns `total` and `files` (`path`, `title`). `400` for a bad value.

`chapters-job` answers `202` `{"started", "files"}`. `400` when nothing is left or the feature is off, `404` for an
unknown server.

### Older results

See [After an upgrade, will files be redone?](faq.md#after-an-upgrade-will-files-be-redone). `{feature}` is `previews`,
`chapter_thumbnails`, `intro_credits`, `loudness` or `voice`.

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/results-versions` | `features`: `key`, `label`, `count`, `since`, `line`, `offer`, `show`, `enabled`. |
| POST | `/api/results-versions/{feature}/redo` | Redo only the older results. `202` `{"job_ids"}`. |
| POST | `/api/results-versions/{feature}/keep` | Keep them. `{"ok": true}`, `404` for an unknown feature. |

For `intro_credits`, `redo` only takes the files the installed version can change. An optional
`{"server_id", "library_id"}` redoes one library.

`redo` gets `400` when the feature is off everywhere or the library can't be redone, and `404` for an unknown feature.

### Pause schedule

| Method | Endpoint | Description |
|---|---|---|
| GET, POST | `/api/quiet-hours` | **Settings → Pause schedule**. |

```json
{"enabled": true, "windows": [{"start": "09:00", "end": "17:00", "days": ["mon", "tue"]}]}
```

- `days` (`mon`-`sun`, default all) are the days a window starts.
- The response adds `day_basis: "start"` and `currently_in_quiet_window`.
- `400` for a bad window, including one whose `start` and `end` are the same.

### Settings & setup

| Method | Endpoint | Description |
|---|---|---|
| PUT | `/api/settings/log-level` | `{"log_level"}`: `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. |
| POST | `/api/settings/validate-local-path` | `{"path"}`. Returns `exists`, `readable`, `error`. |
| POST | `/api/settings/validate-plex-config-folder` | `{"path"}`. Looks for `Media/localhost`. |
| POST | `/api/settings/validate-jellyfin-config-folder` | `{"path"}`. Returns `exists`, `valid_jellyfin_structure`, `writable`, `detail`, `error`. |
| GET | `/api/settings/backups` | The settings file backups. |
| POST | `/api/settings/backups/restore` | `{"file", "backup"}`; without `backup`, the newest. |
| POST | `/api/settings/full-backup/download` | A zip of your config. Signed-in browser only. |
| POST | `/api/settings/full-backup/restore` | Upload that zip. Signed-in browser only. |

`validate-plex-config-folder` returns `exists`, `valid_plex_structure`, `shard_count`, `writable`, `detail`, `error` and
`suggested_folder`. The last is set when Plex's folder is inside the one you gave.

#### Settings backups

`GET /api/settings/backups` returns `files`, the backups of `settings.json`, `schedules.json`, `webhook_history.json`
and `setup_state.json`. `markers_restore_pending` means a database restore waits for a restart.

`backups/restore` backs up the current file first. `404` for no such backup. `409` for one that is unreadable or from a
newer version, and nothing changes.

#### Full backup download and restore

A token header is not enough for these two routes.

The zip holds `settings.json`, `schedules.json`, `webhook_history.json`, `auth.json` and the Intro & Credits database.

> [!WARNING]
> `auth.json` holds your access token. Keep the zip private.

To restore, send it as multipart field `backup`, up to 2 GiB.

- A zip that fails a check changes nothing.
- Current files are backed up first.
- The database is restored at the next start.

It returns `success`, `restored`, `markers_restore_pending`, `token_from_env` and `warning`.

### Servers (beyond [Multi-media-server endpoints](#multi-media-server-endpoints))

| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/servers/{id}/test-connection` | Test a saved server. |
| POST | `/api/servers/{id}/check-files` | Check that this app can find the server's files on disk. |
| PATCH | `/api/servers/{id}/enabled` | `{"enabled": bool}`. |
| POST | `/api/servers/{id}/vendor-extraction` | Turn the server's own preview generation during scans on or off. |
| POST | `/api/servers/{id}/scheduled-trickplay` | Jellyfin only. `{"enabled": bool}` for its scheduled trickplay task. |
| POST | `/api/servers/{id}/trickplay-options` | Jellyfin only. Match the tile size and interval to what this app writes. |

`test-connection` takes optional `{url, verify_ssl, auth}`, which is tested and not saved. A new scheme, host or port
needs `auth`.

`vendor-extraction` takes `{"scan_extraction": bool}` and optional `library_ids`. It returns `ok`, `results`,
`ok_count`, `error_count`, `total`, `scan_extraction` and `error`.

`trickplay-options` changes Jellyfin's server-wide settings and adds this app's width. It returns `ok`, `error`,
`before` and `after`.

#### Check a server's files

`check-files` looks for one video from each folder of each enabled library. A folder that holds none of a library's
first 200 videos is looked for itself, and is listed only when it can't be used.

Optional `path_mappings` and `library_ids` are used instead of the saved ones. Nothing is saved. `502` if the check
fails.

It returns `files`, `saves_beside_the_video` and `suggested_mappings` (`remote_prefix`, `local_prefix`). A file has
`library_id`, `library`, `server_path`, `local_path`, `status`, `reason`, `title` and `size`. `status` is `ok`,
`read_only`, `unreadable`, `not_found`, `empty` or `unlisted`.

### Preview files (BIF viewer)

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/bif/info?path=` | Facts about one `.bif` file. |
| GET | `/api/bif/frame?path=&index=` | One JPEG (`index` from 0). |

`path` must be a `.bif` in the Plex config folder, a server's library folders or the local side of its path mappings.
Otherwise the answer is `400`.

`info` returns `path`, `version`, `frame_count`, `frame_interval_ms`, `file_size`, `created_at`, `avg_frame_size`,
`min_frame_size`, `max_frame_size`, `suspect_frame_count` and `suspect_frame_indices`.

### Webhooks (beyond [Webhook endpoints](#webhook-endpoints))

| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/webhooks/sportarr` | For [Sportarr](https://github.com/Sportarr/Sportarr): Sonarr's format, or a flat `filePath`. |
| GET | `/api/webhooks/pending` | `pending`: `key`, `source`, `file_count`, `first_title`, `fire_at`, `remaining_seconds`. |

### System & diagnostics

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/system/timezone` | `timezone`, `tz_env_set`, and `warning` when it looks unset. |
| GET | `/api/system/media-servers` | Whether each server can be reached. |
| GET | `/api/system/vulkan` | `device`, plus `warning` (HTML) when Dolby Vision Profile 5 previews will have wrong colours. |
| GET | `/api/system/vulkan/debug` | Plain-text report to attach to GitHub issues. |
| GET | `/api/system/config-health` | `config`: whether the config folder is writable, and advisories. |
| POST | `/api/system/config-health/dismiss` | Hide one advisory for good. `{"kind"}`. |
| POST | `/api/system/rescan-gpus` | Detect GPUs again. `gpus`, `gpu_check_unfinished`, `gpu_check_error`. |
| GET | `/api/system/version` | The installed and latest versions. |
| GET | `/api/system/browse` | Sub-folders of `?path=` (default `/`). |
| GET | `/api/system/notifications` | `notifications`. |
| POST | `/api/system/notifications/{id}/dismiss` | Hide a notification until the next restart. |
| POST | `/api/system/notifications/{id}/dismiss-permanent` | Hide it for good. |
| POST | `/api/system/notifications/reset-dismissed` | Bring dismissed ones back. |
| GET | `/api/system/whats-new` | `{has_new, entries}`: release notes since you last looked. |
| POST | `/api/system/whats-new/dismiss` | Mark them seen. |
| GET | `/api/logs/history` | Older log lines. |

#### System responses

`media-servers` returns `servers`, `cached` and `ttl`. A server has `id`, `name`, `type`, `enabled`, `url`, `status`,
`error` and `server_id`. `status` is `connected`, `unreachable`, `unauthorised`, `disabled` or `misconfigured`.

`version` returns `current_version`, `latest_version` (may be `null`), `update_available`, `install_type`, `label` and
`state` (`update`, `current`, `unreleased`, `unknown`).

`browse` takes `?include_files=1` to add videos and `?show_hidden=1` for dot entries. System folders are refused
(`403`).

`logs/history` takes `?limit=` (default 500, max 2000), `?level=` (minimum) and `?before=` (ISO 8601). It returns
`lines`, `has_more` and `oldest_ts`.

#### Dismissing notifications

- `media_mount_unhealthy` also comes back before a restart when a folder has a new problem.
- Dismissing `results_versions`, `schema_migration_completed` or `worker_groups_switched_off` lasts past a restart.
- Both routes get `400` for an unknown id.

`dismiss-permanent` also gets `400` for a card that only dismisses until restart:

- `media_mount_unhealthy`
- `library_health_check_failed`
- `results_versions`
- `gpu_keeps_failing_<device>`
- `credits_on_cpu_<device>`
- `node:<id>:<kind>`

---

## Rate limiting

Wrong access tokens and webhook secrets are limited per client address:

| Where | Wrong tries a minute |
|---|---|
| Token headers | 10 |
| Webhooks | 10 |
| Sign-in page | 5 |
| `POST /api/auth/login` | 10 |

There is also a limit of 60 a minute per network connection (such as a reverse proxy). Wrong codes and keys from worker
nodes are limited too.

Over a limit, even the right token gets `429` until the minute is up. A webhook with the right webhook secret and a
worker node with its own key still get through. Right ones never count.

These endpoints are limited on every call, per client address:

| Endpoint | Limit |
|----------|-------|
| `POST /api/inspector/status`, `GET /api/inspector/frames` | 120 per minute |
| `POST /api/inspector/show` | 60 per minute |
| `POST /api/inspector/delete-preview` | 30 per minute |
| `GET /api/media/search` | 20 per minute |

---

[Back to Docs](README.md) · [Main README](https://github.com/stevezau/media_preview_generator/blob/dev/README.md)
