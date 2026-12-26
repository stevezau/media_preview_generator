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

function Get-Tray {
    Get-Process -Name "MediaPreviewNode" -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -and $_.Path.StartsWith("$InstallDir\", [StringComparison]::OrdinalIgnoreCase) }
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
    $trays = @(Get-Tray)
    $trays.Count -eq 1 -and [bool]([Windows32]::ClassesOf($trays[0].Id) -like "MediaPreviewNode*SystemTrayIcon")
}

"Taskbar on this machine: $([Windows32]::FindWindow('Shell_TrayWnd', $null) -ne [IntPtr]::Zero)"
"Explorer running: $([bool](Get-Process -Name explorer -ErrorAction SilentlyContinue))"

# An install without the icon, as an earlier version left it, then an update that adds it.
& (Join-Path $Package "install.ps1") -Port $Port -PlexConfigDir $plex -NoIcon
Check (-not (Get-Tray)) "-NoIcon starts no icon"
Check (-not (Test-Path -LiteralPath $TrayShortcut)) "-NoIcon leaves no Start menu shortcut"
Check (-not (Get-ItemProperty $RunKey -Name $TrayRunValue -ErrorAction SilentlyContinue)) "-NoIcon leaves no logon entry"

& (Join-Path $Package "install.ps1") -Port $Port -PlexConfigDir $plex
Check (Wait-Until { Test-TrayWindow }) "the update starts one icon, with its notification window"
$entry = (Get-ItemProperty $RunKey).$TrayRunValue
Check ($entry -eq "`"$TrayExe`" --port $Port") "the icon's logon entry: $entry"
$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($TrayShortcut)
Check ($shortcut.TargetPath -eq $TrayExe -and $shortcut.Arguments -eq "--start --port $Port") `
    "the Start menu shortcut starts the node and shows the icon"
Check (Wait-Until { (Test-Path $trayLog) -and (Get-Content -Raw $trayLog) -match "\(" }) "the running icon looked at the node"
"--- tray.log ---"; Get-Content $trayLog
Check ((Get-Content -Raw $trayLog) -notmatch $key) "the icon's log doesn't hold the key"

$first = @(Get-Tray)[0].Id
$second = Start-Process -FilePath $TrayExe -ArgumentList "--port $Port" -PassThru
Check ($second.WaitForExit(30000)) "a second start exits"
Check (@(Get-Tray).Count -eq 1 -and @(Get-Tray)[0].Id -eq $first) "and leaves the first icon alone"

# The icon's own Restart, Show log, Quit and start, on the node the logon entry starts.
& $Python $Proof --install-dir $InstallDir --port $Port --starter logon
Check ($LASTEXITCODE -eq 0) "the menu works on a node started at logon"

# Opening Media Preview Node from the Start menu after the node stopped.
Stop-OwnTray
Get-OwnNode | Stop-Process -Force
Check (Wait-Until { -not (Test-Node) }) "the node is stopped"
Start-Process -FilePath $TrayShortcut
Check (Wait-Until { Test-Node }) "the Start menu shortcut starts the stopped node"
Check (Wait-Until { Test-TrayWindow }) "and shows the icon"

# An update over a running icon.
$old = @(Get-Tray)[0].Id
& (Join-Path $Package "install.ps1") -Port $Port -PlexConfigDir $plex
Check (Wait-Until { (Test-TrayWindow) -and @(Get-Tray)[0].Id -ne $old }) "an update replaces the running icon"
Check (Test-Node) "and the node runs"

& (Join-Path $Package "install.ps1") -Port $Port -PlexConfigDir $plex -NoIcon
Check (-not (Get-Tray) -and -not (Test-Path -LiteralPath $TrayShortcut)) "-NoIcon removes an icon that was there"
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

# For information, not asserted: may a token without administrator rights end and run the task?
$out = Join-Path $env:RUNNER_TEMP "restricted.txt"
$probe = Join-Path $env:RUNNER_TEMP "restricted.cmd"
Set-Content -Path $probe -Encoding ascii -Value @(
    "@echo off",
    "whoami /groups | findstr S-1-5-32-544 > `"$out`" 2>&1",
    "schtasks /End /TN `"$TaskName`" >> `"$out`" 2>&1",
    "schtasks /Run /TN `"$TaskName`" >> `"$out`" 2>&1",
    "echo done >> `"$out`""
)
Start-Process -FilePath "runas.exe" -ArgumentList "/trustlevel:0x20000", "`"$probe`""
if (Wait-Until { (Test-Path $out) -and (Get-Content -Raw $out) -match "done" }) {
    "--- restricted token (its administrators group, then schtasks /End and /Run) ---"
    Get-Content $out
} else {
    "The restricted-token probe didn't finish."
}

$installed = Join-Path $InstallDir "uninstall.ps1"
Push-Location $env:RUNNER_TEMP
& $installed -RemoveData -RemoveUndoRecord
Pop-Location
Check (-not (Get-Tray) -and -not (Test-Node)) "uninstall stops the icon and the node"
Check (-not (Test-Path $InstallDir)) "removes the program folder"
Check (-not (Test-Path -LiteralPath $TrayShortcut)) "removes the Start menu shortcut"
Check (-not (Get-ItemProperty $RunKey -Name $TrayRunValue -ErrorAction SilentlyContinue)) "removes the icon's logon entry"
