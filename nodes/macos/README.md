# Plex database node for macOS

A small program that runs beside Plex Media Server on a Mac with Apple silicon. It lets Media Preview Generator write
into Plex's database: Intro & Credits markers, chapter thumbnails, loudness, voice activity (node 1.3.0 or newer) and
Library Health counts.

To lend this Mac's GPU to the app, install a worker node: see [README-worker.md](README-worker.md).

## Do you need it?

Yes, when both of these are true:

- Plex runs on the Mac with the normal Plex app, and keeps its data on the Mac's own disk (by default
  `~/Library/Application Support/Plex Media Server`).
- The app runs somewhere else: a NAS, a Linux server, or Docker, including Docker Desktop on the same Mac.

Writing to Plex's database from Docker Desktop (a Linux virtual machine) or over a network share can corrupt it.

No, when Plex's config folder is on a network share. The node refuses it.

## What you need

- A Mac with Apple silicon (M1 or newer), with Plex installed and running as one macOS user. Install the node as that
  user.
- The app, reachable from this Mac over your network.
- `PlexDbNode-macos.tar.gz`, from the **Plex database node** release on the
  [Releases page](https://github.com/stevezau/media_preview_generator/releases). Take the newest one.

## Install

The app can write a Terminal command that downloads and installs the node: **Settings → Nodes → Add node → Open Plex's
database**, then choose **Mac**. To install by hand:

1. Open Terminal, signed in to the Mac as the user Plex runs as.
2. Unpack the download and run the installer from it:

   ```bash
   cd ~/Downloads
   tar -xzf PlexDbNode-macos.tar.gz
   ./PlexDbNode-macos/install.sh
   ```

The installer prints an **address** and a **key**. The node starts at every login of this user, and gets a
[menu bar icon](../../docs/guides.md#menu-bar-icon). The program goes in
`~/Library/Application Support/MediaPreviewGenerator/PlexDbNode`.

## Add it in the app

If you used the app's command, set the port in the address to the one the installer printed, then click **Connect** on the
same screen. Otherwise:

1. Open **Settings → Nodes → Add node** and click **Connect by address instead**.
2. Enter the address (such as `http://<this Mac>:9494`) and the key the installer printed. For the app in Docker Desktop
   on the same Mac, use `host.docker.internal` and the port the installer printed, such as
   `http://host.docker.internal:9494`.
3. Click **Connect**, pick your Plex under **Use it for**, then click **Add node**.

## Install options

Add these to the install command.

| Option | What it does |
|---|---|
| `--allow-firewall` | Lets other machines reach the node when the macOS firewall is on. Asks for your password once. |
| `--port 9500` | Listens on this port. Without it, a new node takes 9494 or the next free port, and an update keeps the node's port. |
| `--no-icon` | Leaves out the menu bar icon. |
| `--plex-config-dir "/Volumes/Data/Plex Media Server"` | Names Plex's config folder. |

### Plex's data in another folder

You rarely need `--plex-config-dir`. Plex for macOS always uses `~/Library/Application Support/Plex Media Server`, and if
you moved the data to another disk with a symlink from there, the node follows it.

For any other folder, the node can't tell which Plex it belongs to and refuses loudness and chapter thumbnails.

### Your own key

Set it before installing:

```bash
NODE_KEY=your-key ./PlexDbNode-macos/install.sh
```

The installer saves it, so it survives a restart.

### Where the node keeps its files

The folder is `~/Library/Application Support/MediaPreviewGenerator/node`. It holds the key and id (`node.json`), the log
(`logs/node.log`) and the loudness undo record (`loudness-writes.jsonl`).

## Update

When the node is too old, **Update** on its card in the app gives you the command
([Updating a node](https://mediapreviewgenerator.dev/guides/#updating-a-node)). To update at any time:

1. Download the newest release and unpack it.
2. Run `install.sh` again as the same user, with the options you installed with.

The key and the undo record stay. The node's version doesn't have to match the app's.

## Uninstall

Run this in Terminal as the same user:

```bash
~/Library/Application\ Support/MediaPreviewGenerator/PlexDbNode/uninstall.sh
```

This removes the program, its login entry and its firewall entry. The menu bar icon goes too, unless the worker node is
installed. The node's data folder stays.

Then delete the node under **Settings → Nodes** in the app.

### Delete the node's data too

The loudness undo record is the only way to put Plex's audio tracks back. To undo loudness writes after removing the
node, install it again first.

| Option | What it deletes |
|---|---|
| `--remove-data` | The key and log. The undo record stays. |
| `--remove-undo-record` | The loudness undo record. |

## Undoing loudness writes

Quit Plex. Then count what would be put back:

```bash
~/Library/Application\ Support/MediaPreviewGenerator/PlexDbNode/PlexDbNode --undo-loudness --dry-run
```

Run it again without `--dry-run` to restore. [Undoing it](../../docs/plex-loudness-normalization.md#undoing-it) says what
it restores and what it leaves alone.

## Why it runs at login

Plex's database files belong to the macOS user Plex runs as, so the node runs as that user. It starts when the user logs
in, needs no administrator rights and restarts if it stops.

The download isn't notarized by Apple. The installer clears its quarantine flag, so macOS starts it without asking.

To build the node yourself, see [CONTRIBUTING.md](../../CONTRIBUTING.md#building-the-macos-node).
