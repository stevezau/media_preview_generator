# Lab servers on a lab host

Throwaway Plex, Emby and Jellyfin servers on a lab host, used for proofs during development. Never prove
server behaviour on the production Plex. `docs/design/` is excluded from the site build, so this
page never ships.

## Current state (2026-12-03)

The long-lived lab is gone: no `mlab-*` containers and no `mlab_*` volumes are left on the lab host, so the
claimed lab Plex, the plugin installs and the "Open Films" libraries no longer exist. Only the empty
`mlab` Docker network remains. To see what the old lab had (containers, ports, volumes), read this file
before commit 75ef6e55: `git show 75ef6e55:docs/design/lab-servers.md`.

Build what a proof needs, then remove it. Name every container `lab-<purpose>` so it is easy to find and
clean up.

## Building a throwaway server

- **Ports:** bind to `127.0.0.1` only. Avoid 8096, 8097 and 32401, which `tests/integration` uses.
- **Media:** mount single season or movie folders from `/data_16tb*` with `:ro`. Never write under
  `/data*`. For Emby BIFs or Jellyfin trickplay next to the video, use a writable copy of a sample film
  under a lab media folder on the lab host.
- **Plex:** `plexinc/pms-docker:latest` answers API calls unclaimed, but only for requests that come from
  its own network namespace. Anything that needs Plex Pass (marker settings, serving markers) needs a
  claim: ask the owner for a https://plex.tv/claim token, `POST /myplex/claim?token=...`, and remove the
  server from their account when done.
- **Jellyfin and Emby:** finish the first-run wizard through the API (`/Startup/Configuration`,
  `/Startup/User`, `/Startup/Complete`), sign in with `/Users/AuthenticateByName`, and add libraries with
  `POST /Library/VirtualFolders`.
- **Plugins:** build in `mcr.microsoft.com/dotnet/sdk:9.0`. Emby needs reference DLLs copied from the
  running server's `/system/`.
- **App under test:** run the image being proved (for example `stevezzau/media_preview_generator:dev`)
  with a new config volume of its own.

## Reaching an unclaimed Plex from another container

Run nginx in Plex's network namespace (`--network container:lab-plex`) so its requests count as local,
and have it drop `X-Plex-Token` before passing them on. Without both, unclaimed Plex returns 401.

```nginx
server {
    listen 32499;
    location / {
        proxy_set_header X-Plex-Token "";
        proxy_pass http://127.0.0.1:32400;
    }
}
```

## HTTPS proofs

To prove certificate handling (#471), put the same nginx in front with `listen ... ssl` and a
self-signed certificate made with `openssl req -x509` whose name covers only a hostname (for example
`plex.home`). Connecting by IP then fails verification, and connecting by that name with
`REQUESTS_CA_BUNDLE` pointing at the certificate passes. When nginx proxies to another container by name
through a variable in `proxy_pass`, it needs `resolver 127.0.0.11;` (Docker's DNS), or it returns 502.

## Cleaning up

Remove the containers and their volumes when the proof is done (`docker run --rm`, or `docker rm -v`).
Files written as root inside a bind mount can only be removed through a container, for example
`docker run --rm -v <dir>:/d alpine rm -rf /d/<name>`. Never remove anything under `/data*`.
