#requires -Version 7.0
param([Parameter(Mandatory)][string]$CandidateDirectory, [string]$TargetDirectory = (Join-Path $PSScriptRoot '..\..'))
$ErrorActionPreference = 'Stop'
$candidate = [System.IO.Path]::GetFullPath($CandidateDirectory)
$target = [System.IO.Path]::GetFullPath($TargetDirectory)
if (-not (Test-Path -LiteralPath $target -PathType Container)) { throw 'The target project directory must already exist.' }
& (Join-Path $PSScriptRoot 'Test-LauncherCandidate.ps1') -CandidateDirectory $candidate
$source = Join-Path $candidate 'AnimaRandomStudio.exe'
$sourceHash = (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash
$backup = $null
$entry = Join-Path $target 'AnimaRandomStudio.exe'
$temporary = Join-Path $target ('.anima-entry-' + [Guid]::NewGuid().ToString('N') + '.tmp')
try {
    Copy-Item -LiteralPath $source -Destination $temporary
    if ((Get-FileHash -LiteralPath $temporary -Algorithm SHA256).Hash -ne $sourceHash) {
        throw 'Staged entry does not match the validated candidate.'
    }
    if (Test-Path -LiteralPath $entry) {
        $backupRoot = Join-Path $target '.launcher'
        [System.IO.Directory]::CreateDirectory($backupRoot) | Out-Null
        $backup = Join-Path $backupRoot ('entry-backup-' + [Guid]::NewGuid().ToString('N') + '.exe')
        Copy-Item -LiteralPath $entry -Destination $backup
        if ((Get-FileHash -LiteralPath $backup).Hash -ne (Get-FileHash -LiteralPath $entry).Hash) {
            throw 'The old entry changed while creating its backup. Original entry retained.'
        }
    }
    [System.IO.File]::Move($temporary, $entry, $true)
} finally { if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary } }
if ((Get-FileHash -LiteralPath $entry -Algorithm SHA256).Hash -ne $sourceHash) { throw "Entry hash mismatch. Previous version retained at $backup" }
[ordered]@{ entry = $entry; backup = $backup; sha256 = $sourceHash.ToLowerInvariant(); packageFormat = 'single-exe-v1' } | ConvertTo-Json
