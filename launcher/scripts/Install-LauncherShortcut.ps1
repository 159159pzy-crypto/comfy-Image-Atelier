param(
    [Parameter(Mandatory)][string]$ExecutablePath,
    [string]$ShortcutDirectory = [Environment]::GetFolderPath('Desktop'),
    [string[]]$KnownEntryPaths = @()
)
$ErrorActionPreference = 'Stop'
$target = [System.IO.Path]::GetFullPath($ExecutablePath)
if (-not (Test-Path -LiteralPath $target -PathType Leaf)) { throw 'Launcher shortcut requires an existing executable.' }
$directory = [System.IO.Path]::GetFullPath($ShortcutDirectory)
if (-not (Test-Path -LiteralPath $directory -PathType Container)) { throw 'Shortcut directory does not exist.' }
$known = @($KnownEntryPaths) + $target
function Test-OwnedTarget([string]$Path) {
    if (-not $Path -or -not [System.IO.Path]::IsPathFullyQualified($Path)) { return $false }
    try {
        $resolved = [System.IO.Path]::GetFullPath($Path)
        foreach ($entry in $known) {
            if ($entry -and [System.IO.Path]::IsPathFullyQualified($entry) -and $resolved.Equals([System.IO.Path]::GetFullPath($entry), [StringComparison]::OrdinalIgnoreCase)) { return $true }
        }
    } catch { return $false }
    return $false
}
function Test-ShortcutFile([string]$Path) {
    try { $attributes = [IO.File]::GetAttributes($Path) }
    catch [IO.FileNotFoundException] { return $false }
    if ($attributes -band ([IO.FileAttributes]::Directory -bor [IO.FileAttributes]::ReparsePoint)) {
        throw "Cannot confirm shortcut ownership: $Path"
    }
    return $true
}
$shell = New-Object -ComObject WScript.Shell
$shortcut = Join-Path $directory 'Comfy Image Atelier.lnk'
$existing = Test-ShortcutFile $shortcut
$link = $shell.CreateShortcut($shortcut)
if ($existing -and ($link.Arguments -cne '' -or !(Test-OwnedTarget $link.TargetPath))) {
    throw 'The new shortcut name has custom arguments or an unknown target. Rename it before creating a launcher shortcut.'
}
$link.TargetPath = $target
$link.WorkingDirectory = Split-Path $target -Parent
$link.IconLocation = "$target,0"
$link.Save()
if (!(Test-ShortcutFile $shortcut)) { throw 'The launcher shortcut was not saved.' }
$saved = $shell.CreateShortcut($shortcut)
if ($saved.Arguments -cne '' -or $saved.TargetPath -ine $target) { throw 'Cannot verify the saved launcher shortcut.' }
$legacyPath = Join-Path $directory 'Anima Random Studio.lnk'
if (Test-ShortcutFile $legacyPath) {
    $legacy = $shell.CreateShortcut($legacyPath)
    if ($legacy.Arguments -ceq '' -and (Test-OwnedTarget $legacy.TargetPath)) {
        Remove-Item -LiteralPath $legacyPath
    }
}
