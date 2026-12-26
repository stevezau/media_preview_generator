<#
.SYNOPSIS
    Stop and remove the Plex database node for this Windows user.

.DESCRIPTION
    Stops the node and its icon, removes their logon entries, the Start menu shortcut and the program folder, and removes its start-at-boot task and firewall
    rule when there are any (asking for elevation once; if that doesn't run, nothing is removed). The node's own
    folder (%LOCALAPPDATA%\MediaPreviewGenerator\node: its id, key, log and loudness undo record) stays, so a
    reinstall keeps the key the app already has.

    -RemoveData deletes the id, key and log. The loudness undo record (loudness-writes.jsonl) stays unless you add
    -RemoveUndoRecord: it is the only way to put back the Plex audio tracks the node wrote loudness to.
#>
[CmdletBinding()]
param(
    [switch]$RemoveData,
    [switch]$RemoveUndoRecord
)
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$Common = Join-Path $PSScriptRoot "_common.ps1"
if (-not (Test-Path -LiteralPath $Common)) {
    throw "Couldn't find _common.ps1 next to this script, so nothing was changed. Unzip the whole download."
}
. $Common

$UndoRecord = "loudness-writes.jsonl"

# This script may run from the program folder it deletes, and Windows can't delete a process's working folder.
Set-Location $env:USERPROFILE
[Environment]::CurrentDirectory = $env:USERPROFILE

$elevated = @()
# A task registered from an elevated prompt may be hidden from this user; install.ps1 leaves a marker for it.
if ((Test-Path $TaskMarker) -or (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)) {
    $elevated += "Unregister-ScheduledTask -TaskName $(ConvertTo-Literal $TaskName) -Confirm:`$false " +
        "-ErrorAction SilentlyContinue"
}
if (Test-FirewallRule) {
    $elevated += "Remove-NetFirewallRule -DisplayName $(ConvertTo-Literal $RuleName)"
}

# The task's copy may run with administrator rights a normal window can't stop; Task Scheduler stops it for its user.
# Stopped before the task is unregistered: after that, nothing here could stop it.
Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
Wait-TaskStopped

if ($elevated) {
    New-Item -ItemType Directory -Force -Path $NodeDir | Out-Null
    try {
        Invoke-Elevated ($elevated -join "; ") (Join-Path $NodeDir "uninstall-elevated.log")
    } catch {
        # Nothing removed yet, so running this again retries all of it; the task's node starts again meanwhile.
        Start-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        throw "The administrator step didn't run, so nothing was removed: $($_.Exception.Message)"
    }
}

Stop-OwnTray
Remove-TrayEntries
Get-OwnNode | Stop-Process -Force
Start-Sleep -Milliseconds 500
Remove-ItemProperty -Path $RunKey -Name $RunValue -ErrorAction SilentlyContinue
# A stopped node's files stay locked for a moment after it exits.
for ($i = 0; (Test-Path $InstallDir) -and $i -lt 20; $i++) {
    Remove-Item -Recurse -Force $InstallDir -ErrorAction SilentlyContinue
    if (Test-Path $InstallDir) { Start-Sleep -Milliseconds 500 }
}
if (Test-Path $InstallDir) { Remove-Item -Recurse -Force $InstallDir }

if (Test-Path $NodeDir) {
    Get-ChildItem -Force $NodeDir |
        Where-Object { if ($_.Name -eq $UndoRecord) { $RemoveUndoRecord } else { $RemoveData } } |
        Remove-Item -Recurse -Force
    if ($RemoveData -and -not (Get-ChildItem -Force $NodeDir)) { Remove-Item -Force $NodeDir }
}

$record = Join-Path $NodeDir $UndoRecord
if ($RemoveData -and (Test-Path $record)) {
    $kept = " Its loudness undo record stays: $record"
} elseif (Test-Path $record) {
    $kept = " Its key and loudness undo record stay in $NodeDir."
} elseif (-not $RemoveData -and (Test-Path $NodeDir)) {
    $kept = " Its key stays in $NodeDir."
} else {
    $kept = ""
}
"The Plex database node is removed." + $kept
