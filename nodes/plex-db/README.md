# Plex database node

A small container you run next to Plex. It lets Media Preview Generator on another machine write into Plex's database:
Intro & Credits markers, chapter thumbnails, loudness and voice activity. It also reads Library Health's database counts
(Photo libraries need 1.3.2 or newer).

The image and container are named `plex-marker-agent`.

Plex installed without Docker: use the [Windows node](../windows/README.md) or the [macOS node](../macos/README.md).

## Do you need it?

Only when the app and Plex run on different machines. On one machine, the app writes Plex's database itself.

Writing to Plex's database over NFS, SMB or a Docker Desktop share can corrupt it, so the app and the node refuse. This
node is the only supported way to write markers, loudness or voice activity to a Plex on another machine.

## What you need

- Docker (or Docker Compose) on the machine Plex runs on.
- The path of Plex's config folder on that machine.
- The user and group ID (`PUID` / `PGID`) Plex runs as. A node running as anyone else starts and looks healthy, then
  writes nothing.

## Install

The app writes the command for you, with a key in it: **Settings → Nodes → Add node → Open Plex's database**. To install
it yourself, use Docker Compose or `docker run`.

### Install with Docker Compose

1. Make a folder for the node and put [`docker-compose.yml`](docker-compose.yml) in it.
2. Create a `.env` file beside it:

   ```bash
   {
     printf 'NODE_KEY=%s\n' "$(openssl rand -hex 24)"
     printf 'PLEX_CONFIG=%s\n' /path/to/plex/config
     printf 'PUID=%s\nPGID=%s\n' 1000 1000
   } > .env
   chmod 600 .env
   ```

3. Start it:

   ```bash
   docker compose up -d
   ```

### Install with docker run

Make the same `.env` file, so the node gets your key. Then run this from the folder that has it:

```bash
# --user takes no .env value here; put the uid:gid that owns Plex's database in it yourself.
docker run -d --name plex-marker-agent --restart unless-stopped \
  --user 1000:1000 \
  --env-file .env \
  -e PLEX_CONFIG_DIR="/plex/Library/Application Support/Plex Media Server" \
  -v /path/to/plex/config:/plex \
  -v plex-db-node-config:/config \
  -p 9494:9494 \
  --security-opt no-new-privileges:true --cap-drop ALL \
  ghcr.io/stevezau/plex-marker-agent:1.3.4
```

## Add it in the app

If you used the app's command, click **Connect** on the same screen. Otherwise:

1. Open **Settings → Nodes → Add node** and click **Connect by address instead**.
2. Enter the address (`http://<this-machine>:9494`) and the same key.
3. Click **Connect**, pick your Plex under **Use it for**, then click **Add node**.

You can do this while Intro & Credits is off. Chapter thumbnails have their own switch on the server's **Processing**
tab and need neither the marker confirmation nor Plex Pass.

## Settings

| Setting | What it is |
|---|---|
| `NODE_KEY` | The key the app and node share. |
| `AGENT_TOKEN` | Another name for `NODE_KEY`, used when `NODE_KEY` isn't set. |
| `PLEX_CONFIG` | Plex's config folder on this host. Compose only, and required. |
| `PLEX_CONFIG_DIR` | Plex's config folder as the container sees it. |
| `NODE_PORT` | The port the node listens on (default `9494`). |
| `NODE_NAME` | The name the app shows (Compose default `plex-database`). |
| `NODE_ROLES` | Set to `plex_db` by the image. Leave it. |
| `AGENT_BIND` | The host address to publish on (default `0.0.0.0`, all interfaces). Compose only. |
| `PUID` / `PGID` | The user that owns Plex's database (default `1000`). |

- Run the node on the same machine as Plex, with the same folder. A copy, a snapshot or a different mount of the folder
  is refused.
- Run one node per Plex.
- The key is all that stands between a caller and Plex's database. Keep the port on your LAN and never publish it to the
  internet.
- Over plain `http` the key is sent unencrypted. If others on your network could read its traffic, put the node
  [behind an `https` proxy](https://mediapreviewgenerator.dev/guides/#a-node-behind-a-reverse-proxy).

### The node's key

- A key is 16 to 200 printable ASCII characters with no spaces. It is never logged when you set it.
- Without `NODE_KEY`, the node makes one on first start, keeps it in `/config/node.json` and prints it once in
  `docker logs`.
- To read it from a file (a Docker secret), set `FILE__NODE_KEY` or `FILE__AGENT_TOKEN` to the file's path.
- An `AGENT_TOKEN` can be up to 200 characters. A short one works, with a warning.

To make a key:

```bash
openssl rand -hex 24
```

### Port and user with docker run

- `PUID` and `PGID` are the values Plex's container uses. With `docker run`, set them with `--user <uid>:<gid>`.
- If you change `NODE_PORT` with `docker run`, change `-p` to match. Compose publishes the same port.
- `AGENT_PORT` is used when `NODE_PORT` isn't set.
- If the host has several addresses, set `AGENT_BIND` to the LAN address the app uses.

## Update

Update the node before the app. Its version doesn't have to match the app's. The app says when it needs an update, needs
1.3.0 or newer, and writes nothing through an older node.

When the node is too old, **Update** on its card in the app shows the steps
([Updating a node](https://mediapreviewgenerator.dev/guides/#updating-a-node)). To update at any time with
Compose:

1. Set the new version's tag in `docker-compose.yml`.
2. Run:

   ```bash
   docker compose pull
   docker compose up -d
   ```

The `/config` volume stays.

With `docker run`, pull the new tag, remove the container, then run your command again with the new tag:

```bash
docker rm -f plex-marker-agent
```

### Loudness asks for a volume at /config

Add `-v plex-db-node-config:/config` to your `docker run`, or the compose file's `volumes:` line.

### If your `.env` has `AGENT_TOKEN`<a id="replace-the-plex-marker-agent"></a>

Keep that `.env`: it still works. Use this page's compose file and run `docker compose up -d`.

## Remove

1. In the app, set **Plex database** to **Open it from this app** under **Servers → your Plex → Edit → Connection**.
2. Delete the node under **Settings → Nodes**. The app tells you if something still uses it.
3. Run `docker compose down` in the node's folder, or `docker rm -f plex-marker-agent`.

`docker compose down -v` also deletes the `/config` volume and the loudness undo record in it. Undo your loudness writes
before you do that. Follow [Undoing it](../../docs/plex-loudness-normalization.md#undoing-it) and run the command in
this container.

## What it touches

In the Plex config folder it writes `Plug-in Support/Databases/com.plexapp.plugins.library.db`, and
`com.plexapp.plugins.library.blobs.db` beside it (voice activity only):

- markers, one item at a time;
- chapter thumbnail references on chapters Plex already has;
- loudness values on audio streams, and the item's "analysed" mark;
- voice activity: one audio file's speech map and done mark. It also removes Plex's cached subtitle shifts for that
  file.

Library Health's queries only read.

It writes the loudness undo record to `/config/loudness-writes.jsonl`. Keep `/config` a named volume or a mounted folder.
Without one, an update throws away the undo record and the node's id, so the node writes no loudness.

The node also:

- reads Plex's machine identifier from `Preferences.xml`, so a node beside the wrong Plex is refused;
- never takes a database path or SQL from the app, and never creates Plex's marker tag;
- refuses a database that isn't on a local disk or has a schema it doesn't know.

## When something is wrong

| What you see | What to do |
|---|---|
| Can't reach it | Start the node, and check the address and port. Markers wait. |
| Key refused | On the node's **Settings** tab in the app, enter its `NODE_KEY`, `AGENT_TOKEN` or the key it printed. |
| Update needed | The message says whether to update the app or the node. |
| "is next to a different Plex server" | Fix the address. It points at another Plex's node. |
| "Plex's database is on a network share" | Mount Plex's config folder from a local disk of the Plex machine. |
| "Plex doesn't have its database open through the folder the Plex database node was given" | Start Plex, and check that the node mounts the same folder Plex uses. |
| "Plex hasn't created its marker tag yet" | Run Plex's own intro or credits detection once on any item. |

The log shows one line per item or stream written:

```bash
docker logs plex-marker-agent
```

## Building it

Run this from the repository root:

```bash
docker build -f nodes/plex-db/Dockerfile -t plex-marker-agent:dev .
```

The image installs `requirements.lock.txt`. After editing `requirements.txt`, regenerate the lock with the command at
the top of the `Dockerfile`. A `marker-agent-v<version>` tag releases the image; the version is `AGENT_VERSION` in
`media_preview_generator/nodes/server/plex_db.py`.

Don't rename the `ghcr.io/stevezau/plex-marker-agent` image or the `marker-agent-v*` tags: installed nodes would stop
getting updates.

## The contract

For proxy rules and debugging.

- Everything is `POST` with a JSON body, except `/v1/health`, `/v1/ping`, `/v1/info` and `/v1/log`.
- Every request except `/v1/health` carries `Authorization: Bearer <key>`.
- `/v1/info` and `/v1/log` carry `X-MPG-Node-Protocol: 1`.
- Every request except `/v1/health`, `/v1/ping`, `/v1/info` and `/v1/log` carries `X-Marker-Agent-Protocol: 1`.
- Protocol 2 is protocol 1 plus `X-MPG-Node-Uid: <the node's id>`, so a node with another id refuses the request.
- Every answer but `/v1/log`'s carries `{"agent": {"version", "protocols", "capabilities"}}`.

| Endpoint | What it does | Answers |
|---|---|---|
| `GET /v1/health` | Container health check. No key. | `{"ok": true, "agent": …}` |
| `GET /v1/ping` | Version, capabilities, which Plex, database file present. | `agent.capabilities`, `result.db_present`, `result.machine_identifier` |
| `GET /v1/info` | What the app's node checks read. | `node`, `platform`, `plex_db`, `agent` |
| `GET /v1/log?lines=N` | Recent log lines (200 by default, 2000 at most). | `lines` |
| `POST /v1/checks/file` | Is the database found, local, writable and open in Plex? | `result.report`, `result.machine_identifier` |
| `POST /v1/checks/db` | Schema, marker data and marker tag checks. | `result.report` |
| `POST /v1/item/read` | One item's parts. | `result.item` |
| `POST /v1/item/write` | Write one item's markers. | `result.write` |
| `POST /v1/item/remove-own` | Delete Plex's own markers of the asked types from one item. | `result.removed` |
| `POST /v1/items/shown` | What items show of the markers the app left. | `result.batch` |
| `POST /v1/item/exists` | Does Plex still have this item? | `result.exists` |
| `POST /v1/chapters/{check,read,register}` | Chapter thumbnails (needs Plex 1.43.4 or newer). | `result.report` / `result.target` / `result.registered` |
| `POST /v1/loudness/{file_checks,check,streams,snapshot,write,mark}` | Loudness (needs Plex 1.43.4 or newer). | `result.report` / `result.streams`, `result.in_plex` / `result.snapshot` / `result.written` / `result.marked` |
| `POST /v1/voice/{file_checks,check,parts,blob_ids,write}` | Voice activity. | `result.report` / `result.parts`, `result.in_plex` / `result.part_ids` / `result.written` |
| `POST /v1/library-health/rows` | Library Health's counts. | `result.rows` |

Every loudness and voice route except `file_checks` sends `machine_identifier` and `pms_version`. The voice map is
`blob_b64`, at most 320 KiB before encoding.

| Status | Meaning |
|---|---|
| `200` | A result. |
| `400` | A body the node can't read. |
| `401` | No key or a wrong one. |
| `409` | A refusal: network filesystem, unknown schema, missing marker tag, Plex busy, unknown protocol, `wrong_node`. |
| `413` | A body over 512 KB. |
| `429` | `rate_limited`, with `Retry-After`, after too many wrong keys from one address. The right key still gets in when it has 32 characters or more. |

`agent.capabilities` can list `chapters_v1`, `loudness_v1`, `library_health_v1`, `remove_own_markers`, `voice_v1` and
`library_health_photo_v1`.
