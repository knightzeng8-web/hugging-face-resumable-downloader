[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$Job,

    [ValidateSet('Register', 'Start', 'Status', 'Remove')]
    [string]$Action = 'Register',

    [string]$Python
)

$ErrorActionPreference = 'Stop'
$jobPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Job)
if (-not $jobPath.EndsWith('.hf-job.json', [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Provide the saved .hf-job.json path.'
}

$hash = [Security.Cryptography.SHA256]::Create()
try {
    $pathHash = $hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($jobPath.ToUpperInvariant()))
} finally {
    $hash.Dispose()
}
$taskName = 'HF-Resume-' + ([BitConverter]::ToString($pathHash).Replace('-', '').Substring(0, 16))

switch ($Action) {
    'Start' {
        Start-ScheduledTask -TaskName $taskName
        break
    }
    'Status' {
        Get-ScheduledTask -TaskName $taskName | Select-Object TaskName, State
        Get-ScheduledTaskInfo -TaskName $taskName | Select-Object LastRunTime, LastTaskResult, NextRunTime
        break
    }
    'Remove' {
        $existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        if ($existing) {
            if ($existing.State -eq 'Running') {
                Stop-ScheduledTask -TaskName $taskName
            }
            Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
        }
        break
    }
    'Register' {
        $jobPath = (Resolve-Path -LiteralPath $jobPath).Path
        $downloader = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'hf_fetch.py')).Path
        if (!$Python) {
            $Python = (Get-Command python -CommandType Application | Select-Object -First 1).Source
        }
        $Python = (Resolve-Path -LiteralPath $Python).Path
        $windowless = Join-Path (Split-Path -LiteralPath $Python) 'pythonw.exe'
        if (!(Test-Path -LiteralPath $windowless -PathType Leaf)) {
            throw 'Select a Python installation with pythonw.exe for background operation.'
        }
        $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
        $taskAction = New-ScheduledTaskAction -Execute $windowless -Argument ('"{0}" --job "{1}"' -f $downloader, $jobPath)
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
        $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
        $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
            -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 2)
        Register-ScheduledTask -TaskName $taskName -Action $taskAction -Trigger $trigger -Principal $principal `
            -Settings $settings -Description 'Resume one public Hugging Face file using its pinned, saved job.' -Force |
            Select-Object TaskName, State
        break
    }
}
