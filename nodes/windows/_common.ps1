# What install.ps1 and uninstall.ps1 share: the folders and names one creates and the other removes, and the steps both
# take with them. Dot-sourced, never run; it must sit next to the script that sources it.

$InstallDir = Join-Path $env:LOCALAPPDATA "Programs\MediaPreviewGenerator\PlexDbNode"
$NodeDir = Join-Path $env:LOCALAPPDATA "MediaPreviewGenerator\node"
$RunKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
$RunValue = "MediaPreviewGeneratorPlexDbNode"
# Per user: each user's node is a program of its own, and one user mustn't replace or remove another user's.
$RuleName = "Media Preview Generator Plex database node ($env:USERNAME)"
$TaskName = "Media Preview Generator Plex database node ($env:USERNAME)"
# Left in the program folder by -AtStartup: a task registered from an elevated prompt may be hidden from this user.
$TaskMarker = Join-Path $InstallDir "starts-at-boot"
# The notification area icon: its program, its own logon entry and its Start menu shortcut.
$TrayExe = Join-Path $InstallDir "MediaPreviewNode.exe"
$TrayRunValue = "MediaPreviewGeneratorNodeTray"
$TrayShortcut = Join-Path ([Environment]::GetFolderPath("Programs")) "Media Preview Node.lnk"

function ConvertTo-Literal([string]$Value) {
    # A single-quoted PowerShell string. PowerShell also ends one at a typographic quote (U+2018 to U+201B),
    # so this escapes those too, not only the plain quote.
    "'" + [Management.Automation.Language.CodeGeneration]::EscapeSingleQuotedStringContent($Value) + "'"
}

function Invoke-Elevated([string]$Command, [string]$LogFile) {
    # Encoded: the elevated PowerShell gets the command intact, whatever spaces and quotes the paths hold. Its window
    # closes when it ends, so a failure is written to $LogFile and shown here.
    $wrapped = "`$ErrorActionPreference = 'Stop'; try { $Command } catch { " +
        "`$_ | Out-File -Encoding utf8 -LiteralPath $(ConvertTo-Literal $LogFile); exit 1 }"
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($wrapped))
    $arguments = "-NoProfile -NonInteractive -EncodedCommand $encoded"
    Remove-Item -LiteralPath $LogFile -ErrorAction SilentlyContinue
    $principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    if ($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        $process = Start-Process -FilePath "powershell.exe" -Wait -PassThru -WindowStyle Hidden -ArgumentList $arguments
    } else {
        $process = Start-Process -FilePath "powershell.exe" -Verb RunAs -Wait -PassThru -ArgumentList $arguments
    }
    if ($process.ExitCode) {
        $why = if (Test-Path -LiteralPath $LogFile) { (Get-Content -Raw -LiteralPath $LogFile).Trim() } else { "" }
        throw "The administrator step failed (exit $($process.ExitCode)). $why Run this again from a normal PowerShell window."
    }
}

function Test-FirewallRule {
    # Get-NetFirewallRule is "Access is denied" in a normal window; the firewall's COM object still lists the rules.
    [bool]((New-Object -ComObject HNetCfg.FwPolicy2).Rules | Where-Object { $_.Name -eq $RuleName })
}

function Wait-TaskStopped {
    # Stop-ScheduledTask returns before the process has gone, and a normal window can't even read that process's path.
    for ($i = 0; $i -lt 20; $i++) {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if (-not $task -or $task.State -ne "Running") { return }
        Start-Sleep -Milliseconds 500
    }
    # Its files would stay locked, and only Task Scheduler can stop it from here.
    throw "The node's start-at-boot task didn't stop within 10 seconds, so nothing was changed. Run this again."
}

function Get-OwnNode {
    # Only this user's copy: another Windows user's node isn't ours to stop, and its path can't even be read here.
    Get-Process -Name "PlexDbNode", "PlexDbNode-debug" -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -and $_.Path.StartsWith("$InstallDir\", [StringComparison]::OrdinalIgnoreCase) }
}

function Get-OwnTray {
    Get-Process -Name "MediaPreviewNode" -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -and $_.Path.StartsWith("$InstallDir\", [StringComparison]::OrdinalIgnoreCase) }
}

function Stop-OwnTray {
    # Never an error: an icon that can't be stopped mustn't stop an install or uninstall of the node.
    foreach ($tray in @(Get-OwnTray)) {
        Stop-Process -InputObject $tray -Force -ErrorAction SilentlyContinue
        Wait-Process -InputObject $tray -Timeout 10 -ErrorAction SilentlyContinue
    }
}

function Remove-TrayEntries {
    Remove-ItemProperty -Path $RunKey -Name $TrayRunValue -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $TrayShortcut -Force -ErrorAction SilentlyContinue
}
