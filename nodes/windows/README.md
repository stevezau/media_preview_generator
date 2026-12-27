# Plex database node for Windows

A small program that runs beside Plex Media Server on Windows. It lets Media Preview Generator, running on another
machine, write into Plex's database: Intro & Credits markers, chapter thumbnails, loudness,
voice activity (node 1.3.0 or newer) and Library Health counts.

## Do you need it?

Yes, when both of these are true:

- Plex runs on Windows with the normal Plex installer, and keeps its data on a local disk of that PC (NTFS or ReFS,
  by default `%LOCALAPPDATA%\Plex Media Server`).
- The app runs somewhere else: a NAS, a Linux server, or Docker, including Docker Desktop on the same PC.

SQLite's locks only work between programs on one machine. Writing to Plex's database from Docker Desktop or over a
network share can corrupt it.

No, when:

- The app runs natively on the same PC as Plex. It opens the database itself.
- Plex runs in Docker Desktop (WSL 2) or another Linux container. Use the [Linux node](../plex-db/) in the same
  Docker setup.
- Plex's config folder is on a network drive. The node refuses it.

## What you need

- Windows with Plex installed and used by one Windows user. Install the node as that user.
- The app, reachable from this PC over your network.
- `PlexDbNode-windows.zip`, from the **Plex database node** release on the
  [Releases page](https://github.com/stevezau/media_preview_generator/releases). Take the newest one.

## Install

The app writes a PowerShell command that does all of this: **Settings → Nodes → Add node → Open Plex's database →
Windows**. By hand:

1. Unzip `PlexDbNode-windows.zip` anywhere and keep its files together.
2. Sign in to Windows as the user Plex runs as. Open PowerShell in the unzipped folder and run:

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install.ps1
   ```

   It copies the program to `%LOCALAPPDATA%\Programs\MediaPreviewGenerator\PlexDbNode`, makes it start at every logon
   of this user, starts it, adds [its icon](#the-icon), and prints an **address** and a **key**.
3. If the app runs on another machine, Windows may ask whether to allow `PlexDbNode.exe` through the firewall. Allow it
   on private networks. Or run the installer with `-AddFirewallRule` (below). With Docker Desktop on the same PC no
   rule is needed.

## Add it in the app

With the app's own command, click **Connect** on the same screen. Otherwise:

1. Open **Settings → Nodes → Add node** and click **Connect by address instead**.
2. Enter the address and the key the installer printed. The address is `http://<this PC>:9494`. For the app in Docker
   Desktop on the same PC, use `http://host.docker.internal:9494`.
3. Click **Connect**, pick your Plex under **Use it for**, then click **Add node**.

## The icon

**Media Preview Node** sits in the notification area of the user who installed the node (Windows may put it behind the
**^** arrow). Its menu shows whether the node is ready and when the app last asked it something, and its name and
version.

- **Show log** opens `node.log`.
- **Restart** stops the node and starts it again. It also starts a stopped node.
- **Quit** stops the node and removes the icon. The node starts again the next time you sign in, or when you open
  **Media Preview Node** from the Start menu.

With `-AtStartup` the node runs before anyone signs in, and the icon appears when that user signs in.

## Install options

Add these to the install command.

| Option | What it does |
|---|---|
| `-AtStartup` | Starts the node when Windows starts, before anyone signs in, instead of at logon. |
| `-NoIcon` | Leaves out the notification area icon and its Start menu shortcut, and removes them if they are there. |
| `-AddFirewallRule` | Lets other machines on private and domain networks reach the node (port 9494). |
| `-Port 9500` | Listens on another port. |
| `-PlexConfigDir "D:\PlexData\Plex Media Server"` | Names Plex's config folder. |

`-AtStartup`: use it when Plex runs as a Windows service or starts at boot. The user must be an administrator, and the installer asks for administrator rights once. If you decline, the node keeps starting at logon. Windows can't show its firewall question to a program started before sign-in, so add `-AddFirewallRule` when the app is on another machine.

`-AddFirewallRule`: asks for administrator rights once. It also removes the block Windows adds when its firewall question is dismissed.

`-PlexConfigDir`: you rarely need it. The node finds the folder from Plex's own `LocalAppDataPath` registry value, else `%LOCALAPPDATA%\Plex Media Server`. Name only that folder. Plex on Windows keeps its server id in the registry, so for any other folder the node can't tell which Plex it belongs to and refuses loudness and chapter thumbnails.

The node keeps its id, key, log and loudness undo record in `%LOCALAPPDATA%\MediaPreviewGenerator\node`
(`node.json`, `logs\node.log`, `loudness-writes.jsonl`). The icon's own log is `logs\tray.log`. To use a key of your
own, set it before installing (`$env:NODE_KEY = "..."`). The installer saves it in `node.json`, so it survives a reboot.

## Update

1. Download the newest release and unzip it.
2. Run `install.ps1` again as the same user, with the options you installed with (`-Port`, `-PlexConfigDir`,
   `-AtStartup`, `-NoIcon`).

It replaces the program and keeps the key and the undo record. The node's version doesn't have to match the app's.
The app shows **Update needed** when the node is too old.

## Uninstall

Run this in PowerShell as the same user:

```powershell
powershell -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\Programs\MediaPreviewGenerator\PlexDbNode\uninstall.ps1"
```

This removes the program, its icon, the Start menu shortcut and the startup entries, plus the boot task and firewall
rule if you added them. It keeps the node's data folder.
`-RemoveData` also deletes the key and log, but keeps the loudness undo record, the only way to put Plex's audio
tracks back. Add `-RemoveUndoRecord` to delete the loudness undo record too. To undo loudness writes after removing
the node, install it again first.

Then delete the node under **Settings → Nodes** in the app.

## Undoing loudness writes

Stop Plex, then in PowerShell:

```powershell
& "$env:LOCALAPPDATA\Programs\MediaPreviewGenerator\PlexDbNode\PlexDbNode-debug.exe" --undo-loudness --dry-run
```

`--dry-run` only counts what would be put back. Run it again without `--dry-run` to restore. What it restores and what it leaves alone is in
[Undoing it](../../docs/plex-loudness-normalization.md#undoing-it).

## Why it runs as your user

The node runs as the Windows user Plex runs as, because Plex's database files belong to that user. By default it starts
at that user's logon and needs no administrator rights. With `-AtStartup` it starts at boot through a scheduled task,
without a stored password. That task has the user's full administrator rights and can't open network shares.
Uninstalling removes it.

To build the node yourself, see [CONTRIBUTING.md](../../CONTRIBUTING.md#building-the-windows-node).
