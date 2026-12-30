# Plex database node for Windows

A small program that runs beside Plex Media Server on Windows. It lets Media Preview Generator, running on another
machine, write into Plex's database: Intro & Credits markers, chapter thumbnails, loudness, voice activity (node 1.3.0 or
newer) and Library Health counts.

## Do you need it?

Yes, when both of these are true:

- Plex runs on Windows with the normal Plex installer, and keeps its data on a local disk of that PC (NTFS or ReFS,
  by default `%LOCALAPPDATA%\Plex Media Server`).
- The app runs somewhere else: a NAS, a Linux server, or Docker, including Docker Desktop on the same PC.

Writing to Plex's database from Docker Desktop or over a network share can corrupt it.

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

The app can write a PowerShell command that downloads and installs the node: **Settings → Nodes → Add node → Open Plex's
database**, then choose **Windows**. To install by hand:

1. Unzip `PlexDbNode-windows.zip` anywhere and keep its files together.
2. Sign in to Windows as the user Plex runs as. Open PowerShell in the unzipped folder and run:

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install.ps1
   ```

3. If Windows asks whether to allow `PlexDbNode.exe` through the firewall and the app is on another machine, allow it on
   private networks. You can use `-AddFirewallRule` instead (see [Install options](#install-options)).

The installer prints an **address** and a **key**. The node starts at every logon of this user and gets
[an icon](#the-icon). The program goes in `%LOCALAPPDATA%\Programs\MediaPreviewGenerator\PlexDbNode`.

With the app in Docker Desktop on the same PC, you need no firewall rule.

## Add it in the app

If you used the app's command, click **Connect** on the same screen. Otherwise:

1. Open **Settings → Nodes → Add node** and click **Connect by address instead**.
2. Enter the address (`http://<this PC>:9494`) and the key the installer printed. For the app in Docker Desktop on the
   same PC, the address is `http://host.docker.internal:9494`.
3. Click **Connect**, pick your Plex under **Use it for**, then click **Add node**.

## The icon

**Media Preview Node** sits in the notification area of the user who installed the node. Windows may put it behind the
**^** arrow.

Its menu shows whether the node is ready, when the app last asked it something, and its name and version.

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

### Start the node before anyone signs in

Use `-AtStartup` when Plex runs as a Windows service or starts at boot.

- The user must be an administrator. The installer asks for administrator rights once, and if you decline, the node
  starts at logon.
- Windows can't show its firewall question before sign-in. If the app is on another machine, add `-AddFirewallRule` too.

### Open the Windows firewall

`-AddFirewallRule` asks for administrator rights once. It also removes the block Windows adds when you dismiss its
firewall question.

### Plex's data in another Windows folder

You rarely need `-PlexConfigDir`. The node reads the folder from Plex's `LocalAppDataPath` registry value, or uses
`%LOCALAPPDATA%\Plex Media Server`.

Name only the folder Plex uses. For any other folder, the node can't tell which Plex it belongs to and refuses loudness
and chapter thumbnails.

### Your own key on Windows

Set it in PowerShell before installing, then run the installer in the same window:

```powershell
$env:NODE_KEY = "your-key"
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

The installer saves it, so it survives a reboot.

### Where the Windows node keeps its files

The folder is `%LOCALAPPDATA%\MediaPreviewGenerator\node`. It holds the key and id (`node.json`), the logs
(`logs\node.log`, and `logs\tray.log` for the icon) and the loudness undo record (`loudness-writes.jsonl`).

## Update

When the node is too old, **Update** on its card in the app gives you the command
([Updating a node](https://mediapreviewgenerator.dev/guides/#updating-a-node)). To update at any time:

1. Download the newest release and unzip it.
2. Run `install.ps1` again as the same user, with the options you installed with (`-Port`, `-PlexConfigDir`,
   `-AtStartup`, `-NoIcon`).

The key and the undo record stay. The node's version doesn't have to match the app's.

## Uninstall

Run this in PowerShell as the same user:

```powershell
powershell -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\Programs\MediaPreviewGenerator\PlexDbNode\uninstall.ps1"
```

This removes the program, its icon, the Start menu shortcut and the startup entries, plus the boot task and firewall
rule if you added them. The node's data folder stays.

Then delete the node under **Settings → Nodes** in the app.

### Delete the Windows node's data too

The loudness undo record is the only way to put Plex's audio tracks back. To undo loudness writes after removing the
node, install it again first.

| Option | What it deletes |
|---|---|
| `-RemoveData` | The key and log. The undo record stays. |
| `-RemoveUndoRecord` | The loudness undo record. |

## Undoing loudness writes

Stop Plex. Then count what would be put back, in PowerShell:

```powershell
& "$env:LOCALAPPDATA\Programs\MediaPreviewGenerator\PlexDbNode\PlexDbNode-debug.exe" --undo-loudness --dry-run
```

Run it again without `--dry-run` to restore. [Undoing it](../../docs/plex-loudness-normalization.md#undoing-it) says what
it restores and what it leaves alone.

## Why it runs as your user

Plex's database files belong to the Windows user Plex runs as, so the node runs as that user. By default it starts at
the user's logon and needs no administrator rights.

With `-AtStartup` it starts at boot through a scheduled task, with no stored password. That task has the user's full
administrator rights and can't open network shares, and uninstalling removes it.

To build the node yourself, see [CONTRIBUTING.md](../../CONTRIBUTING.md#building-the-windows-node).
