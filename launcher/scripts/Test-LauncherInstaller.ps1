param([Parameter(Mandatory)][string]$CandidateDirectory, [string]$TestRoot = '')
$ErrorActionPreference = 'Stop'
if (![Environment]::Is64BitProcess) { throw 'Use 64-bit PowerShell to verify the installer registry view.' }
$repo = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$candidate = [System.IO.Path]::GetFullPath($CandidateDirectory)
$id = 'AnimaRandomStudio.Test.' + [Guid]::NewGuid().ToString('N')
if (-not $TestRoot) { $TestRoot = Join-Path $repo ('output\launcher-installer-tests\' + $id) }
$root = [System.IO.Path]::GetFullPath($TestRoot)
function Assert-TargetsUnused([string[]]$Paths) {
    foreach ($path in $Paths) {
        if (Test-Path -LiteralPath $path) { throw "Isolated target already exists: $path" }
        if ($path.StartsWith('HKCU:\')) { continue }
        if ($path -notmatch '^[A-Z]:\\') { throw "Expected a local path: $path" }
        for ($parent = [IO.Directory]::GetParent($path); $parent; $parent = $parent.Parent) {
            if ($parent.Exists -and ($parent.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw "Unexpected directory link: $parent"
            }
        }
    }
}
function Invoke-WithTestState([string]$Path, [string]$Json, [scriptblock]$Action) {
    Assert-TargetsUnused @($Path)
    $bytes = [Text.Encoding]::UTF8.GetBytes($Json)
    $stream = [IO.File]::Open($Path, 'CreateNew', 'Write', 'None')
    try { $stream.Write($bytes, 0, $bytes.Length) } finally { $stream.Dispose() }
    $created = [IO.File]::GetCreationTimeUtc($Path)
    try { & $Action } finally {
        $file = [IO.FileInfo]::new($Path)
        if (!$file.Exists -or ($file.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $file.CreationTimeUtc -ne $created -or
            $file.Length -ne $bytes.Length -or [IO.File]::ReadAllText($Path) -cne $Json) {
            throw "Test state changed, refusing cleanup: $Path"
        }
        Remove-Item -LiteralPath $Path
    }
}
function New-TestShortcut([string]$Path, [string]$Target, [string]$Arguments = '') {
    Assert-TargetsUnused @($Path)
    $link = $shell.CreateShortcut($Path)
    $link.TargetPath = $Target
    $link.Arguments = $Arguments
    $link.Save()
    return (Get-FileHash -LiteralPath $Path).Hash
}
$pin = (Get-Content -LiteralPath (Join-Path $repo 'launcher\installer\tools.json') -Raw | ConvertFrom-Json).innoSetup
$compiler = Join-Path $repo ('tools\inno-setup-' + $pin.version + '\ISCC.exe')
if ((Get-FileHash -LiteralPath $compiler -Algorithm SHA256).Hash.ToLowerInvariant() -ne $pin.compilerSha256) { throw 'Pinned Inno compiler unavailable; build a candidate first.' }
$source = Join-Path $candidate 'AnimaRandomStudio.exe'
$info = Get-Content -LiteralPath (Join-Path $candidate 'build-info.json') -Raw | ConvertFrom-Json
$state = Join-Path $root 'state'
$suffix = [Convert]::ToHexString([System.Security.Cryptography.SHA256]::HashData([System.Text.Encoding]::UTF8.GetBytes($state.ToUpperInvariant()))).Substring(0, 12)
$mutex = 'Local\AnimaRandomStudioLauncher-' + $suffix
$output = Join-Path $root 'setup'
$setup = Join-Path $output 'AnimaRandomStudio-Setup-win-x64.exe'
$installed = Join-Path $root 'installed'
$installedExe = Join-Path $installed 'AnimaRandomStudio.exe'
$registryPath = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\' + $id + '_is1'
$programs = Join-Path $installed 'qa-programs'
$desktop = Join-Path $installed 'qa-desktop'
$legacyShortcut = Join-Path $programs ($id + '.Legacy.lnk')
$newShortcut = Join-Path $programs ($id + '.lnk')
$legacyDesktop = Join-Path $desktop ($id + '.Legacy.lnk')
$newDesktop = Join-Path $desktop ($id + '.lnk')
$shortTemp = Join-Path ([IO.Path]::GetTempPath()) ('anima-installer-' + [Guid]::NewGuid().ToString('N'))
Assert-TargetsUnused @($root, $state, $installed, $output, $registryPath, $programs, $desktop,
                       $legacyShortcut, $newShortcut, $legacyDesktop, $newDesktop, $shortTemp)
$existing = $null
if ([Threading.Mutex]::TryOpenExisting($mutex, [ref]$existing)) {
    $existing.Dispose()
    throw 'The isolated launcher mutex already exists.'
}
$null = New-Item -ItemType Directory -Path $root
$null = New-Item -ItemType Directory -Path $shortTemp
$previousHome = $env:ANIMA_LAUNCHER_HOME
$previousExtract = $env:DOTNET_BUNDLE_EXTRACT_BASE_DIR
$previousTemp = $env:TEMP
$previousTmp = $env:TMP
$script:installerRun = 0
function Run-Installer([string]$Executable, [string[]]$Arguments, [bool]$ExpectFailure = $false, [string]$ExpectedMessage = '') {
    $script:installerRun++
    $logPath = Join-Path $root ('installer-' + $script:installerRun + '.log')
    $Arguments = @($Arguments | Where-Object { $_ -notlike '/LOG=*' }) + ('/LOG="' + $logPath + '"')
    $process = Start-Process -FilePath $Executable -ArgumentList $Arguments -PassThru -WindowStyle Hidden
    if (-not $process.WaitForExit(90000)) { $process.Kill(); throw 'Isolated installer timed out.' }
    if ($ExpectFailure -and $process.ExitCode -eq 0) { throw 'Installer unexpectedly accepted a blocked operation.' }
    if ($ExpectFailure -and $ExpectedMessage -and
        (-not (Test-Path -LiteralPath $logPath) -or -not ([System.IO.File]::ReadAllText($logPath).Contains($ExpectedMessage)))) {
        if (Test-Path -LiteralPath $logPath) { Get-Content -LiteralPath $logPath -Tail 60 | Write-Output }
        throw "Installer failed without the expected guard message: $ExpectedMessage"
    }
    if (-not $ExpectFailure -and $process.ExitCode -ne 0) {
        if (Test-Path -LiteralPath $logPath) { Get-Content -LiteralPath $logPath -Tail 60 | Write-Output }
        throw "Isolated installer failed: $($process.ExitCode); log: $logPath"
    }
}
try {
    $env:ANIMA_LAUNCHER_HOME = $state
    # Hosted checkout paths can make native bundle members exceed MAX_PATH.
    # Keep the state/installation paths under test, but use a short extraction cache.
    $env:TEMP = $env:TMP = $shortTemp
    $env:DOTNET_BUNDLE_EXTRACT_BASE_DIR = Join-Path $shortTemp 'bundle'
    & $compiler '/Q' ("/DAppVersion=$($info.version)") ("/DSourceExe=$source") ("/DOutputDirectory=$output") ("/DInstallerAppId=$id") ("/DInstallerMutex=$mutex") (Join-Path $repo 'launcher\installer\AnimaRandomStudio.iss')
    if ($LASTEXITCODE -ne 0) { throw 'Isolated installer test build failed.' }
    [System.IO.Directory]::CreateDirectory($state) | Out-Null
    $sentinel = Join-Path $state 'user-data-preserved.txt'
    [System.IO.File]::WriteAllText($sentinel, 'preserve user data')
    $probeReport = Join-Path $root 'installation-status.json'
    $probeErrors = Join-Path $root 'installation-status-stderr.log'
    $probe = Start-Process -FilePath $source -ArgumentList @('--installation-status', '--report', ('"' + $probeReport + '"')) -PassThru -WindowStyle Hidden -RedirectStandardError $probeErrors
    if (-not $probe.WaitForExit(90000)) { $probe.Kill(); throw 'Installation status preflight timed out.' }
    if ($probe.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $probeReport)) {
        if (Test-Path -LiteralPath $probeErrors) { Get-Content -LiteralPath $probeErrors | Write-Output }
        throw "Installation status preflight failed: $($probe.ExitCode)"
    }
    $probeStatus = Get-Content -LiteralPath $probeReport -Raw | ConvertFrom-Json
    if ($probeStatus.protocolVersion -ne 1 -or $probeStatus.stateDirectory -ne $state -or
        $probeStatus.effectiveVersion -ne $info.version -or $probeStatus.canInstall -ne $true -or
        $probeStatus.running -ne $false -or $probeStatus.updateInProgress -ne $false) {
        throw 'Installation status preflight did not confirm the isolated clean state.'
    }
    Write-Output 'PASS: installation status probe starts and confirms the isolated clean state'
    $arguments = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/NOICONS', ('/DIR="' + $installed + '"'), ('/LOG="' + (Join-Path $root 'install.log') + '"'))
    $updateRoot = Join-Path $state 'launcher-updates'
    [System.IO.Directory]::CreateDirectory($updateRoot) | Out-Null
    $updateState = Join-Path $updateRoot 'state.json'
    $portableState = [ordered]@{ protocolVersion = 1; active = @{ version = '9.0.0'; executable = $source; size = (Get-Item -LiteralPath $source).Length; sha256 = (Get-FileHash -LiteralPath $source).Hash.ToLowerInvariant() } }
    Invoke-WithTestState $updateState ($portableState | ConvertTo-Json -Depth 5) {
        Run-Installer $setup $arguments $true 'A newer launcher is already active. Downgrades are not supported.'
    }
    if (Test-Path -LiteralPath (Join-Path $installed 'AnimaRandomStudio.exe')) { throw 'First-install downgrade guard wrote program files.' }
    Write-Output 'PASS: first Setup refuses a newer active portable launcher in shared state'
    $pending = '{"protocolVersion":1,"pendingTransactionId":"' + [Guid]::NewGuid().ToString('N') + '"}'
    Invoke-WithTestState $updateState $pending {
        Run-Installer $setup $arguments $true 'Close Comfy Image Atelier and wait for its update to finish before installing.'
    }
    Write-Output 'PASS: first Setup refuses a pending portable software update'
    Assert-TargetsUnused @($registryPath, $installedExe, $legacyShortcut, $newShortcut, $legacyDesktop, $newDesktop)
    Run-Installer $setup $arguments
    if ((Get-FileHash -LiteralPath $installedExe).Hash -ne (Get-FileHash -LiteralPath $source).Hash) { throw 'Installed EXE differs from portable EXE.' }
    $registration = Get-ItemProperty -LiteralPath $registryPath
    if ($registration.DisplayName -notlike "$id*" -or $registration.DisplayVersion -ne $info.version -or
        $registration.InstallLocation.TrimEnd('\') -ne $installed -or
        $registration.UninstallString.Trim('"') -ne (Join-Path $installed 'unins000.exe')) {
        throw 'Per-user uninstall registration does not identify this installation.'
    }
    Write-Output 'PASS: per-user install preserves the exact portable EXE bytes'
    $created = $false
    $runningMutex = [Threading.Mutex]::new($true, $mutex, [ref]$created)
    if (!$created) { $runningMutex.Dispose(); throw 'Isolated launcher mutex was taken.' }
    try { Run-Installer $setup $arguments $true } finally { $runningMutex.ReleaseMutex(); $runningMutex.Dispose() }
    Write-Output 'PASS: installer refuses to overwrite a running launcher'
    Invoke-WithTestState $updateState $pending {
        Run-Installer $setup $arguments $true
        Run-Installer (Join-Path $installed 'unins000.exe') @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART') $true
    }
    Write-Output 'PASS: installer and uninstaller refuse a pending software update'
    $downgradeOutput = Join-Path $root 'downgrade'
    & $compiler '/Q' '/DAppVersion=0.0.1' ("/DSourceExe=$source") ("/DOutputDirectory=$downgradeOutput") ("/DInstallerAppId=$id") ("/DInstallerMutex=$mutex") (Join-Path $repo 'launcher\installer\AnimaRandomStudio.iss')
    if ($LASTEXITCODE -ne 0) { throw 'Downgrade fixture build failed.' }
    Run-Installer (Join-Path $downgradeOutput 'AnimaRandomStudio-Setup-win-x64.exe') $arguments $true
    Write-Output 'PASS: installer rejects a downgrade'
    Run-Installer $setup $arguments
    Write-Output 'PASS: equal-version repair succeeds'
    # The test AppId redirects both shell folders to this private installation.
    $null = [IO.Directory]::CreateDirectory($programs)
    $null = [IO.Directory]::CreateDirectory($desktop)
    $shell = New-Object -ComObject WScript.Shell
    $null = New-TestShortcut $legacyShortcut $installedExe
    $oldHash = New-TestShortcut $legacyDesktop $installedExe
    $foreignHash = New-TestShortcut $newDesktop $source
    $iconArguments = @($arguments | Where-Object { $_ -ne '/NOICONS' })
    Run-Installer $setup $iconArguments
    if ((Test-Path -LiteralPath $legacyShortcut) -or !(Test-Path -LiteralPath $newShortcut) -or
        $shell.CreateShortcut($newShortcut).TargetPath -ne $installedExe -or $shell.CreateShortcut($newShortcut).Arguments) {
        throw 'Installer did not replace its confirmed legacy Start menu entry.'
    }
    if ((Get-FileHash -LiteralPath $legacyDesktop).Hash -ne $oldHash -or (Get-FileHash -LiteralPath $newDesktop).Hash -ne $foreignHash) {
        throw 'Installer changed a desktop shortcut when the replacement targeted a different program.'
    }
    $unrelatedHash = New-TestShortcut $legacyShortcut $source
    $desktopArguments = $iconArguments + @('/TASKS=desktopicon')
    Run-Installer $setup $desktopArguments
    $desktopLog = Join-Path $root ('installer-' + $script:installerRun + '.log')
    if (![IO.File]::ReadAllText($desktopLog).Contains("Preserving existing shortcut: $newDesktop", [StringComparison]::OrdinalIgnoreCase)) {
        throw 'The installer did not exercise its desktop shortcut guard.'
    }
    if ((Get-FileHash -LiteralPath $legacyShortcut).Hash -ne $unrelatedHash -or $shell.CreateShortcut($legacyShortcut).TargetPath -ne $source) {
        throw 'Installer changed a legacy-name shortcut targeting another executable.'
    }
    if ((Get-FileHash -LiteralPath $legacyDesktop).Hash -ne $oldHash -or (Get-FileHash -LiteralPath $newDesktop).Hash -ne $foreignHash) {
        throw 'Desktop task overwrote a conflicting shortcut or removed the working legacy entry.'
    }
    $retainedDesktop = Join-Path $root 'foreign-desktop.lnk'
    Assert-TargetsUnused @($retainedDesktop)
    if ((Get-Item -LiteralPath $newDesktop).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Unexpected fixture link.' }
    [IO.File]::Move($newDesktop, $retainedDesktop)
    $customHash = New-TestShortcut $newDesktop $installedExe '--show'
    Run-Installer $setup $desktopArguments
    if ((Get-FileHash -LiteralPath $legacyDesktop).Hash -ne $oldHash -or (Get-FileHash -LiteralPath $newDesktop).Hash -ne $customHash) {
        throw 'Installer treated a shortcut with custom arguments as a matching replacement.'
    }
    Write-Output 'PASS: migration requires matching links and preserves conflicting targets and arguments'
    Run-Installer (Join-Path $installed 'unins000.exe') @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', ('/LOG="' + (Join-Path $root 'uninstall.log') + '"'))
    if ((Test-Path -LiteralPath (Join-Path $installed 'AnimaRandomStudio.exe')) -or (Test-Path -LiteralPath $registryPath)) { throw 'Uninstall did not remove the test program or its isolated registration.' }
    if ((Test-Path -LiteralPath $newShortcut) -or (Get-FileHash -LiteralPath $legacyShortcut).Hash -ne $unrelatedHash -or
        (Get-FileHash -LiteralPath $legacyDesktop).Hash -ne $oldHash -or (Get-FileHash -LiteralPath $newDesktop).Hash -ne $customHash) {
        throw 'Uninstall did not respect shortcut ownership.'
    }
    if ([System.IO.File]::ReadAllText($sentinel) -ne 'preserve user data') { throw 'Uninstall changed shared user data.' }
    Write-Output 'PASS: uninstall removes only program/registration and preserves shared user data'
} finally {
    $env:TEMP = $previousTemp
    $env:TMP = $previousTmp
    $env:ANIMA_LAUNCHER_HOME = $previousHome
    $env:DOTNET_BUNDLE_EXTRACT_BASE_DIR = $previousExtract
}
Write-Output "Installer acceptance retained in $root"
