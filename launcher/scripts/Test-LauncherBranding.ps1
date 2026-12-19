param([string]$TestRoot = '')
$ErrorActionPreference = 'Stop'
$repo = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
if (-not $TestRoot) { $TestRoot = Join-Path $repo ('output\launcher-branding-tests\' + [Guid]::NewGuid().ToString('N')) }
$root = [System.IO.Path]::GetFullPath($TestRoot)
if (Test-Path -LiteralPath $root) { throw 'Branding tests require a new isolated directory.' }
[System.IO.Directory]::CreateDirectory($root) | Out-Null
$executable = Join-Path $root 'AnimaRandomStudio.exe'
$previous = Join-Path $root 'previous.exe'
$foreign = Join-Path $root 'other.exe'
[System.IO.File]::WriteAllText($executable, 'shortcut fixture only')
[System.IO.File]::WriteAllText($previous, 'known previous entry')
[System.IO.File]::WriteAllText($foreign, 'unrelated shortcut fixture')
$shell = New-Object -ComObject WScript.Shell
foreach ($case in @('owned', 'foreign', 'custom-arguments', 'new-name-conflict', 'known-entry',
                    'new-custom-arguments', 'previous-custom-arguments', 'unreadable-link')) {
    $directory = Join-Path $root $case
    [System.IO.Directory]::CreateDirectory($directory) | Out-Null
    $legacyPath = Join-Path $directory 'Anima Random Studio.lnk'
    $newPath = Join-Path $directory 'Comfy Image Atelier.lnk'
    $legacy = $shell.CreateShortcut($legacyPath)
    $legacy.TargetPath = if ($case -eq 'foreign') { $foreign } elseif ($case -eq 'known-entry') { $previous } else { $executable }
    if ($case -eq 'custom-arguments') { $legacy.Arguments = '--custom-user-option' }
    $legacy.Save()
    $legacyHash = (Get-FileHash -LiteralPath $legacyPath).Hash
    if ($case -eq 'unreadable-link') {
        [IO.File]::WriteAllText($newPath, 'not a Windows shortcut')
    } elseif ($case -in 'new-name-conflict','known-entry','new-custom-arguments','previous-custom-arguments') {
        $conflict = $shell.CreateShortcut($newPath)
        $conflict.TargetPath = if ($case -eq 'new-name-conflict') { $foreign } elseif ($case -eq 'new-custom-arguments') { $executable } else { $previous }
        if ($case -like '*-custom-arguments') { $conflict.Arguments = '--diagnose' }
        $conflict.Save()
    }
    $blocked = $case -in 'new-name-conflict','new-custom-arguments','previous-custom-arguments','unreadable-link'
    if ($blocked) { $newHash = (Get-FileHash -LiteralPath $newPath).Hash }
    $failed = $false
    try { & (Join-Path $PSScriptRoot 'Install-LauncherShortcut.ps1') -ExecutablePath $executable -ShortcutDirectory $directory -KnownEntryPaths @($previous) }
    catch { if (!$blocked) { throw }; $failed = $true }
    if ($blocked) {
        if (!$failed -or (Get-FileHash -LiteralPath $newPath).Hash -ne $newHash) { throw "Existing shortcut was not protected: $case" }
        if ($case -eq 'new-name-conflict' -and $shell.CreateShortcut($newPath).TargetPath -ne $foreign) { throw 'Unrelated new-name shortcut was changed.' }
    } else {
        if ($shell.CreateShortcut($newPath).TargetPath -ne $executable -or $shell.CreateShortcut($newPath).Arguments) {
            throw 'New branding shortcut does not point directly to the requested executable.'
        }
    }
    $keep = $case -notin 'owned','known-entry'
    if ((Test-Path -LiteralPath $legacyPath) -ne $keep -or ($keep -and (Get-FileHash -LiteralPath $legacyPath).Hash -ne $legacyHash)) {
        throw "Unexpected legacy shortcut handling: $case"
    }
    Write-Output "PASS: shortcut migration $case"
}
Write-Output "Branding shortcut acceptance retained in $root"
