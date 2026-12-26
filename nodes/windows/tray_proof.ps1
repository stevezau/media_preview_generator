<#
.SYNOPSIS
    CI: prove the notification area icon on a real Windows machine. Installs the node, then removes it.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Package,
    [Parameter(Mandatory)][string]$Python
)
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$Package = (Resolve-Path $Package).Path
$Python = (Resolve-Path $Python).Path
. (Join-Path $Package "_common.ps1")
$Proof = Join-Path $PSScriptRoot "tray_proof.py"
$Port = 9497
$key = -join ((1..32) | ForEach-Object { "{0:x}" -f (Get-Random -Maximum 16) })
"::add-mask::$key"
$env:NODE_KEY = $key
$plex = Join-Path $env:RUNNER_TEMP "tray-plex"
New-Item -ItemType Directory -Force $plex | Out-Null
$trayLog = Join-Path $NodeDir "logs\tray.log"
Remove-Item -LiteralPath $trayLog -ErrorAction SilentlyContinue

function Check([bool]$Condition, [string]$What) {
    if (-not $Condition) {
        if (Test-Path $trayLog) { Write-Host "--- tray.log ---"; Get-Content $trayLog | Write-Host }
        throw "FAIL $What"
    }
    "ok   $What"
}

function Wait-Until([scriptblock]$Condition) {
    for ($i = 0; $i -lt 80; $i++) {
        if (& $Condition) { return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

function Test-Node {
    try { [bool](Invoke-RestMethod "http://127.0.0.1:$Port/v1/health" -TimeoutSec 2) } catch { $false }
}

Add-Type -TypeDefinition @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
public static class Windows32 {
    delegate bool Callback(IntPtr window, IntPtr data);
    [DllImport("user32.dll")] static extern bool EnumWindows(Callback callback, IntPtr data);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr window, out uint pid);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassName(IntPtr window, StringBuilder name, int size);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern IntPtr FindWindow(string name, string title);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr window, uint message, IntPtr w, IntPtr l);
    [DllImport("user32.dll")] static extern IntPtr SendMessage(IntPtr window, uint message, IntPtr w, IntPtr l);
    [DllImport("user32.dll")] static extern int GetMenuItemCount(IntPtr menu);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetMenuString(IntPtr menu, uint item, StringBuilder text, int size, uint flags);
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
    public static List<IntPtr> WindowsOf(uint wanted, string classSuffix, bool visibleOnly) {
        var found = new List<IntPtr>();
        EnumWindows((window, data) => {
            uint pid;
            GetWindowThreadProcessId(window, out pid);
            var name = new StringBuilder(256);
            GetClassName(window, name, name.Capacity);
            if (pid == wanted && name.ToString().EndsWith(classSuffix) && (!visibleOnly || IsWindowVisible(window))) {
                found.Add(window);
            }
            return true;
        }, IntPtr.Zero);
        return found;
    }
    // The text of each entry of an open popup menu (MN_GETHMENU, then MF_BYPOSITION); separators read as "".
    public static List<string> MenuTexts(IntPtr popup) {
        var menu = SendMessage(popup, 0x01E1, IntPtr.Zero, IntPtr.Zero);
        var texts = new List<string>();
        for (uint i = 0; i < GetMenuItemCount(menu); i++) {
            var text = new StringBuilder(256);
            GetMenuString(menu, i, text, text.Capacity, 0x400);
            texts.Add(text.ToString());
        }
        return texts;
    }
    public static List<string> ClassesOf(uint wanted) {
        var found = new List<string>();
        EnumWindows((window, data) => {
            uint pid;
            GetWindowThreadProcessId(window, out pid);
            if (pid == wanted) {
                var name = new StringBuilder(256);
                GetClassName(window, name, name.Capacity);
                found.Add(name.ToString());
            }
            return true;
        }, IntPtr.Zero);
        return found;
    }
}
"@

# One icon, with the window pystray gives it: the process got as far as its message loop.
function Test-TrayWindow {
    $trays = @(Get-OwnTray)
    $trays.Count -eq 1 -and [bool]([Windows32]::ClassesOf($trays[0].Id) -like "MediaPreviewNode*SystemTrayIcon")
}

"Taskbar on this machine: $([Windows32]::FindWindow('Shell_TrayWnd', $null) -ne [IntPtr]::Zero)"
"Explorer running: $([bool](Get-Process -Name explorer -ErrorAction SilentlyContinue))"

# An install without the icon, as an earlier version left it, then an update that adds it.
& (Join-Path $Package "install.ps1") -Port $Port -PlexConfigDir $plex -NoIcon
Check (-not (Get-OwnTray)) "-NoIcon starts no icon"
Check (-not (Test-Path -LiteralPath $TrayShortcut)) "-NoIcon leaves no Start menu shortcut"
Check (-not (Get-ItemProperty $RunKey -Name $TrayRunValue -ErrorAction SilentlyContinue)) "-NoIcon leaves no logon entry"

& (Join-Path $Package "install.ps1") -Port $Port -PlexConfigDir $plex
Check (Wait-Until { Test-TrayWindow }) "the update starts one icon, with its notification window"
$entry = (Get-ItemProperty $RunKey).$TrayRunValue
Check ($entry -eq "`"$TrayExe`" --port $Port") "the icon's logon entry: $entry"
$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($TrayShortcut)
Check ($shortcut.TargetPath -eq $TrayExe -and $shortcut.Arguments -eq "--start --port $Port") `
    "the Start menu shortcut starts the node and shows the icon"
Check (Wait-Until { (Test-Path $trayLog) -and (Get-Content -Raw $trayLog) -match " - Ready\." }) `
    "the running icon reads Ready from the real node"
"--- tray.log ---"; Get-Content $trayLog
Check ((Get-Content -Raw $trayLog) -notmatch $key) "the icon's log doesn't hold the key"

# The running icon's own menu, opened as a right click opens it, then read while the icon keeps looking at the node.
$first = @(Get-OwnTray)[0].Id
function Get-Popup { @([Windows32]::WindowsOf($first, "#32768", $true)) }
function Save-Screen([string]$Name) {
    try {
        Add-Type -AssemblyName System.Windows.Forms, System.Drawing
        $area = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
        $picture = New-Object System.Drawing.Bitmap $area.Width, $area.Height
        ([System.Drawing.Graphics]::FromImage($picture)).CopyFromScreen($area.Location, [System.Drawing.Point]::Empty, $area.Size)
        New-Item -ItemType Directory -Force tray-screens | Out-Null
        $picture.Save((Join-Path (Resolve-Path tray-screens) "$Name.png"))
    } catch { "No screenshot: $($_.Exception.Message)" }
}
[Windows32]::SetCursorPos(600, 600) | Out-Null
foreach ($window in [Windows32]::WindowsOf($first, "SystemTrayIcon", $false)) {
    # pystray's notification (WM_USER + 11) with WM_RBUTTONUP.
    [Windows32]::PostMessage($window, 0x40B, [IntPtr]::Zero, [IntPtr]0x205) | Out-Null
}
Check (Wait-Until { @(Get-Popup).Count -eq 1 }) "a right click opens the running icon's menu"
$popup = @(Get-Popup)[0]
$texts = @([Windows32]::MenuTexts($popup))
Check ($texts.Count -eq 6 -and $texts[0] -like "Ready.*" -and $texts[1] -like "*, version *" -and
    ($texts[3..5] -join ",") -eq "Show log,Restart,Quit") "the menu reads: $($texts -join ' | ')"
Save-Screen "menu-open"
Start-Sleep -Seconds 12
Check (@(Get-Popup).Count -eq 1 -and @(Get-Popup)[0] -eq $popup) "it stays open while the icon looks again"
Check ((@([Windows32]::MenuTexts($popup)) -join "|") -eq ($texts -join "|")) "and its text doesn't change under the pointer"
# WM_CANCELMODE closes a menu.
foreach ($window in [Windows32]::WindowsOf($first, "SystemTrayIcon", $false)) {
    [Windows32]::PostMessage($window, 0x1F, [IntPtr]::Zero, [IntPtr]::Zero) | Out-Null
}
Check (Wait-Until { @(Get-Popup).Count -eq 0 }) "and closes"

$second = Start-Process -FilePath $TrayExe -ArgumentList "--port $Port" -PassThru
Check ($second.WaitForExit(30000)) "a second start exits"
Check (@(Get-OwnTray).Count -eq 1 -and @(Get-OwnTray)[0].Id -eq $first) "and leaves the first icon alone"

# The icon's own Restart, Show log, Quit and start, on the node the logon entry starts.
& $Python $Proof --install-dir $InstallDir --port $Port --starter logon
Check ($LASTEXITCODE -eq 0) "the menu works on a node started at logon"

function Start-Listener([string]$Record, [string]$Mode) {
    Remove-Item -LiteralPath $Record -ErrorAction SilentlyContinue
    Start-Process -FilePath $Python -WindowStyle Hidden -ArgumentList `
        "`"$(Join-Path $PSScriptRoot 'tray_listener.py')`" $Port `"$Record`" $Mode"
}

# By command line: the venv's python.exe starts the real one as a child, and the port may be the node's too.
function Stop-Listener {
    Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
        Where-Object { $_.CommandLine -like "*tray_listener.py*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

# Beside the running node, a socket a connection to 127.0.0.1 would reach first, if Windows allows it.
Stop-OwnTray
Check (Test-Node) "the node runs"
$record = Join-Path $env:RUNNER_TEMP "mapped.txt"
Start-Listener $record "mapped"
Check (Wait-Until { (Test-Path $record) -and (Get-Content -Raw $record) -match "bound|bind refused" }) "the second bind was tried"
"Second bind on ::ffff:127.0.0.1 beside the running node: $(@(Get-Content $record)[0])"
Test-Node | Out-Null
Start-Process -FilePath $TrayExe -ArgumentList "--port $Port"
Check (Wait-Until { Test-TrayWindow }) "the icon runs"
Start-Sleep -Seconds 20
$heard = @(Get-Content $record)
$heard
Check (-not ($heard -match "authorization=Bearer")) "no Authorization reached the second socket"
Stop-OwnTray
Stop-Listener
Check (Wait-Until { Test-Node }) "and the node still answers"

# Another program on a stopped node's port gets no request from the icon, so never the key.
Stop-OwnTray
Get-OwnNode | Stop-Process -Force
Check (Wait-Until { -not (Test-Node) }) "the node is stopped"
$record = Join-Path $env:RUNNER_TEMP "listener.txt"
Start-Listener $record ""
Check (Wait-Until { Test-Node }) "another program listens on the node's port"
Start-Process -FilePath $TrayExe -ArgumentList "--port $Port"
Check (Wait-Until { Test-TrayWindow }) "the icon runs beside it"
Start-Sleep -Seconds 20
$heard = @(Get-Content $record)
$heard
$heard = @($heard | Where-Object { $_ -ne "bound" })
Check ($heard.Count -ge 1 -and -not ($heard -notmatch "^/v1/health authorization=None$")) `
    "it heard only the proof's own health check: nothing from the icon, and no Authorization"
Stop-OwnTray
Stop-Listener
Check (Wait-Until { -not (Test-Node) }) "the other program is gone"

# Opening Media Preview Node from the Start menu after the node stopped.
Start-Process -FilePath $TrayShortcut
Check (Wait-Until { Test-Node }) "the Start menu shortcut starts the stopped node"
Check (Wait-Until { Test-TrayWindow }) "and shows the icon"

# An update over a running icon.
$old = @(Get-OwnTray)[0].Id
& (Join-Path $Package "install.ps1") -Port $Port -PlexConfigDir $plex
Check (Wait-Until { (Test-TrayWindow) -and @(Get-OwnTray)[0].Id -ne $old }) "an update replaces the running icon"
Check (Test-Node) "and the node runs"

& (Join-Path $Package "install.ps1") -Port $Port -PlexConfigDir $plex -NoIcon
Check (-not (Get-OwnTray) -and -not (Test-Path -LiteralPath $TrayShortcut)) "-NoIcon removes an icon that was there"
Check (Test-Node) "and the node runs"

# A download whose icon program is missing still installs a working node.
$broken = Join-Path $env:RUNNER_TEMP "no-icon-download"
Remove-Item -Recurse -Force $broken -ErrorAction SilentlyContinue
Copy-Item -Recurse $Package $broken
Remove-Item -Force (Join-Path $broken "PlexDbNode\MediaPreviewNode.exe")
& (Join-Path $broken "install.ps1") -Port $Port -PlexConfigDir $plex
Check (Test-Node) "a download without the icon installs a working node"

# The boot task's node.
& (Join-Path $Package "install.ps1") -Port $Port -PlexConfigDir $plex -AtStartup
Check (Wait-Until { (Test-TrayWindow) -and (Test-Node) }) "-AtStartup installs the icon too"
& $Python $Proof --install-dir $InstallDir --port $Port --starter task
Check ($LASTEXITCODE -eq 0) "the menu works on a node started at boot"

# What an icon at sign-in does when the boot task's node was quit earlier.
Stop-OwnTray
Stop-ScheduledTask -TaskName $TaskName
Check (Wait-Until { -not (Test-Node) }) "the task's node is stopped"
Start-Process -FilePath $TrayExe -ArgumentList "--port $Port"
Check (Wait-Until { Test-Node }) "the icon starting at sign-in starts the boot task's node"

# A token whose Administrators group is deny-only, as a normal window of an administrator has: it may still stop and
# start the boot task's node, which is what Quit and Restart do.
$out = Join-Path $env:RUNNER_TEMP "restricted.txt"
$probe = Join-Path $env:RUNNER_TEMP "restricted.cmd"
Set-Content -Path $probe -Encoding ascii -Value @(
    "@echo off",
    "whoami /groups | findstr S-1-5-32-544 > `"$out`" 2>&1",
    "schtasks /End /TN `"$TaskName`" >> `"$out`" 2>&1",
    "echo ended with %errorlevel%. >> `"$out`"",
    "schtasks /Run /TN `"$TaskName`" >> `"$out`" 2>&1",
    "echo ran with %errorlevel%. >> `"$out`""
)
Start-Process -FilePath "runas.exe" -ArgumentList "/trustlevel:0x20000", "`"$probe`""
Check (Wait-Until { (Test-Path $out) -and (Get-Content -Raw $out) -match "ran with \d+\." }) "the restricted token's commands ran"
$said = Get-Content -Raw $out
$said
Check ($said -match "deny only") "they ran without administrator rights"
Check ($said -match "ended with 0\." -and $said -match "ran with 0\.") "and ended and started the boot task"
Check (Wait-Until { Test-Node }) "its node answers again"

$installed = Join-Path $InstallDir "uninstall.ps1"
Push-Location $env:RUNNER_TEMP
& $installed -RemoveData -RemoveUndoRecord
Pop-Location
Check (-not (Get-OwnTray) -and -not (Test-Node)) "uninstall stops the icon and the node"
Check (-not (Test-Path $InstallDir)) "removes the program folder"
Check (-not (Test-Path -LiteralPath $TrayShortcut)) "removes the Start menu shortcut"
Check (-not (Get-ItemProperty $RunKey -Name $TrayRunValue -ErrorAction SilentlyContinue)) "removes the icon's logon entry"
