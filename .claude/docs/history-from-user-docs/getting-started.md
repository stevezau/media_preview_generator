# History and internals removed from docs/getting-started.md

Moved verbatim during the slop-review rewrite (lane 10).

## Source heading: Unraid > TRaSH Guide Folder Structure (Plex container setup, not this app; chown/chmod part kept in Unraid section without the history line)

### TRaSH Guide Folder Structure

For users following [TRaSH Guides](https://trash-guides.info/):

1. **Configure Plex Container** — add a second container path:
   - Container path: `/server/media/plex/`
   - Host path: `/mnt/user/media/plex/`

2. **Update Plex Libraries** — use the new mapping:
   - Format: `//server/media/plex/<media-folder>`
   - Example: `//server/media/plex/tv`

3. **Set Permissions:**
   ```bash
   # Make the Plex Media folder writable by the Unraid 'users' group (PGID=100)
   # so this app's container (running as PUID=99 / PGID=100) can write previews into it.
   chown -R 99:100 /mnt/cache/appdata/plex/Library/Application\ Support/Plex\ Media\ Server/Media/
   chmod -R 775   /mnt/cache/appdata/plex/Library/Application\ Support/Plex\ Media\ Server/Media/
   ```
   (Older guides recommended `chmod 777` — that works but grants world-writable access; `chown` + `775` is the safer equivalent.)

## Source heading: Unraid > Important Unraid Notes (PUID table, Network Considerations)

### Important Unraid Notes

**PUID/PGID Values** — Unraid uses `nobody:users` by default:

| Variable | Value | Description |
|----------|-------|-------------|
| `PUID` | `99` | `nobody` user |
| `PGID` | `100` | `users` group |

**Emby or Jellyfin on Unraid** — the commands above are for Plex. For Emby, or Jellyfin in its default layout, change `/data/plex:ro` to `/data/plex:rw`, because those previews are written next to each video. See [Volume Mounts](#volume-mounts).

**Network Considerations** — When completing the Setup Wizard, make sure each media server you pick is reachable from the container (not `localhost` from Unraid's perspective). Plex servers appear in a dropdown after sign-in; Emby and Jellyfin are connected by URL.

## Source heading: Windows (internals)

Then use the same `docker run` command as Linux, including `--gpus all`; see [NVIDIA GPU](#nvidia-gpu) above. There is nothing to install inside WSL itself, and the NVIDIA Container Toolkit step is **not** needed — Docker Desktop wires that up for you.

Omit `--device /dev/dri:/dev/dri` on Windows. Under WSL2 that node is a WSLg/d3d12 stub rather than a real GPU, and passing it through can register a phantom device or muddy vendor detection.

Verify by opening the web UI and checking **Settings → Processing options → GPU device tuning**; your card should be listed with CUDA acceleration.

> [!NOTE]
> Treat WSL2 as best-effort. GPU vendor detection via `lspci` is unreliable inside WSL2, so the app leans on `nvidia-smi` instead and logs a note saying so. If GPU jobs misbehave, run the container on a Linux host.

## Source heading: Common Operations > Image Tags (version banner internals)

| `:X.Y.Z` (version) | A specific release (e.g. `:3.7.5`) | Pinning to a known-good version |
| `:dev` | Every push to `dev` | Bleeding edge — may break |

See the [releases page](https://github.com/stevezau/media_preview_generator/releases) for version history and per-release notes.

The web UI's version banner behaves accordingly: `:latest` / pinned versions
compare against the latest GitHub release; `:dev` compares the baked commit
SHA against the `dev` branch HEAD on GitHub.
