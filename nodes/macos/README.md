# Plex database node for macOS

A small program that runs beside Plex Media Server on a Mac with Apple silicon. It lets Media Preview Generator write
into Plex's database: Intro & Credits markers, chapter thumbnails, loudness,
voice activity (node 1.3.0 or newer) and Library Health counts.

To lend this Mac's GPU to the app, install a worker node: see [README-worker.md](README-worker.md).

## Do you need it?

Yes, when both of these are true:

- Plex runs on the Mac with the normal Plex app, and keeps its data on the Mac's own disk (by default
  `~/Library/Application Support/Plex Media Server`).
- The app runs somewhere else: a NAS, a Linux server, or Docker, including Docker Desktop on the same Mac.

Plex has no API for markers, so the app writes them into Plex's SQLite database. SQLite's locks only work between
programs on the same machine. Docker Desktop runs the app in a Linux virtual machine, and across that boundary, or over a
network share, they can corrupt the database. The node makes the write on Plex's Mac, with the same checks the app runs
when it sits beside Plex.

No, when Plex's config folder is on a network share. SQLite can't be shared safely there, and the node refuses it.

## What you need

- A Mac with Apple silicon (M1 or newer), with Plex installed and running as one macOS user. Install the node as that
  user.
- The app, reachable from this Mac over your network.
- `PlexDbNode-macos.tar.gz`, from the **Plex database node** release on the
  [Releases page](https://github.com/stevezau/media_preview_generator/releases). Take the newest one.

## Install

1. Open Terminal, signed in to the Mac as the user Plex runs as.
2. Unpack the download and run the installer from it:

   ```bash
   cd ~/Downloads
   tar -xzf PlexDbNode-macos.tar.gz
   ./PlexDbNode-macos/install.sh
   ```

   It copies the program to `~/Library/Application Support/MediaPreviewGenerator/PlexDbNode`, makes it start at every
   login of this user, starts it, and prints an **address** and a **key**.

## Add it in the app

1. Open **Settings → Nodes → Add node**.
2. Enter the address and the key the installer printed. The address is `http://<this Mac>:9494`. For the app in Docker
   Desktop on the same Mac, use `http://host.docker.internal:9494`.
3. Open **Servers**, choose your Plex, then **Edit → Connection → Plex database** and select the node.

## Install options

Add these to the install command.

| Option | What it does |
|---|---|
| `--allow-firewall` | Lets other machines reach the node when the macOS firewall is on. Asks for your password once. |
| `--port 9500` | Listens on another port. |
| `--plex-config-dir "/Volumes/Data/Plex Media Server"` | Names Plex's config folder. |

`--plex-config-dir`: you rarely need it. Plex for macOS always uses `~/Library/Application Support/Plex Media Server`,
and the node does too. If you moved Plex's data to another disk with a symlink from that place, the node follows the
symlink. For any other folder the node can't tell which Plex it belongs to and refuses loudness and chapter thumbnails.

The node keeps its id, key, log and loudness undo record in
`~/Library/Application Support/MediaPreviewGenerator/node` (`node.json`, `logs/node.log`, `loudness-writes.jsonl`). To
use a key of your own, set it before installing (`NODE_KEY=... ./PlexDbNode-macos/install.sh`). The installer saves it
in `node.json`, so it survives a restart.

## Update

1. Download the newest release and unpack it.
2. Run `install.sh` again as the same user, with the options you installed with.

It replaces the program and keeps the key and the undo record. The node only has to be new enough, not match the app's
version. The app shows **Update needed** when it isn't.

## Uninstall

Run this in Terminal as the same user:

```bash
~/Library/Application\ Support/MediaPreviewGenerator/PlexDbNode/uninstall.sh
```

This removes the program, its login entry and its firewall entry. It keeps the node's data folder. `--remove-data` also
deletes the key and log, but keeps the loudness undo record, the only way to put Plex's audio tracks back. Add
`--remove-undo-record` to delete the loudness undo record too. To undo loudness writes after removing the node, install
it again first.

Then delete the node under **Settings → Nodes** in the app.

## Undoing loudness writes

Quit Plex, then in Terminal:

```bash
~/Library/Application\ Support/MediaPreviewGenerator/PlexDbNode/PlexDbNode --undo-loudness --dry-run
```

`--dry-run` only counts what would be put back; run it again without `--dry-run` to restore. It finds Plex's database
from its own record, also when you installed with `--plex-config-dir`. What it restores and what it leaves alone is in
[Undoing it](../../docs/plex-loudness-normalization.md#undoing-it).

## Why it runs at login

The node has to run as the same macOS user as Plex, because Plex's database files belong to that user. Plex for macOS
starts when that user logs in, so the node does too, from a launchd agent in `~/Library/LaunchAgents`. It needs no
administrator rights and can't reach anything that user can't. launchd starts it again if it stops.

The download isn't notarized by Apple. The installer clears the download's quarantine flag on the program folder, so
macOS starts it without asking.

To build the node yourself, see [CONTRIBUTING.md](../../CONTRIBUTING.md#building-the-macos-node).
