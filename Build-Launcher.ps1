param(
    [string]$Configuration = 'Release',
    [string]$CertificateThumbprint = '',
    [switch]$InstallShortcut,
    [switch]$InstallRootEntry,
    [switch]$RequireClean,
    [string]$CandidateDirectory = ''
)
$ErrorActionPreference = 'Stop'
$repo = $PSScriptRoot
. (Join-Path $repo 'launcher\scripts\Package-Launcher.ps1')
$localDotnet = Join-Path $repo 'tools\dotnet\dotnet.exe'
$sdk = if (Test-Path -LiteralPath $localDotnet -PathType Leaf) { $localDotnet } else { (Get-Command dotnet -ErrorAction Stop).Source }
$version = [System.IO.File]::ReadAllText((Join-Path $repo 'launcher\version.txt')).Trim()
if ($version -notmatch '^\d+\.\d+\.\d+$') { throw 'launcher/version.txt must contain a semantic release version.' }
$sourceInfo = Get-LauncherSourceInfo $repo
$head = $sourceInfo.sourceCommit
$changes = $sourceInfo.sourceChanges
$sourceDirty = $sourceInfo.sourceDirty
$sourceKind = $sourceInfo.sourceKind
if ($RequireClean -and ($sourceKind -ne 'git-checkout' -or $sourceDirty)) { throw 'Release builds require a clean Git checkout.' }
if (-not $CandidateDirectory) { $CandidateDirectory = Join-Path $repo ('dist\candidates\' + [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ') + '-' + [Guid]::NewGuid().ToString('N').Substring(0, 8)) }
$candidate = [System.IO.Path]::TrimEndingDirectorySeparator([System.IO.Path]::GetFullPath($CandidateDirectory, (Get-Location).Path))
if (Test-Path -LiteralPath $candidate) { throw "Use a new candidate directory; existing output is preserved: $candidate" }
[System.IO.Directory]::CreateDirectory($candidate) | Out-Null
$staging = Join-Path $candidate '.publish-staging'
$content = Join-Path $candidate '.bundle-content'
[System.IO.Directory]::CreateDirectory($content) | Out-Null
[System.IO.Directory]::CreateDirectory($staging) | Out-Null
$profileExport = Join-Path $candidate 'model-profiles.json'
$python = (Get-Command python -ErrorAction Stop).Source
& $python (Join-Path $repo 'launcher\scripts\validate_manifests.py')
if ($LASTEXITCODE -ne 0) { throw 'Manifest validation failed. Install project development dependencies before building.' }
& $python (Join-Path $repo 'launcher\scripts\export_model_profiles.py') --output $profileExport
if ($LASTEXITCODE -ne 0) { throw 'Cannot export model profiles from the WebUI contract.' }
$payload = Join-Path $repo 'launcher\payload.zip'
Add-Type -AssemblyName System.IO.Compression
$stream = [System.IO.File]::Create($payload)
$archive = [System.IO.Compression.ZipArchive]::new($stream, [System.IO.Compression.ZipArchiveMode]::Create)
try {
    $files = @('run.py', 'LICENSE', 'README.md', 'pyproject.toml', 'launcher/version.txt', 'static/atelier-mark.png',
        'anima_webui/_vendor/sd_prompt_reader/LICENSE', 'anima_webui/_vendor/sd_prompt_reader/UPSTREAM.txt')
    $dictionaryDir = 'anima_webui/prompt_editor_assets'
    $dictionary = Get-Content -LiteralPath (Join-Path $repo "$dictionaryDir/manifest.json") -Raw | ConvertFrom-Json
    $files += "$dictionaryDir/tags.sqlite.gz"
    foreach ($sourceInfoEntry in $dictionary.sources) {
        $files += "$dictionaryDir/$($sourceInfoEntry.license_file)"
    }
    if ($sourceKind -eq 'git-checkout') {
        $files += @(& git -C $repo -c core.quotePath=false ls-files --cached --others --exclude-standard -- anima_webui static templates) |
            Where-Object { $_ -ne 'anima_webui/pool_defaults/expression.json' } |
            Where-Object { $_ -match '\.(py|json|js|mjs|css|html|svg)$' -or $_ -match '^anima_webui/krea_defaults/covers/[^/]+\.webp$' }
        if ($LASTEXITCODE -ne 0) { throw 'Cannot enumerate application files.' }
    } else {
        foreach ($folder in @('anima_webui', 'static', 'templates')) {
            $files += Get-ChildItem -LiteralPath (Join-Path $repo $folder) -File -Recurse |
                Where-Object { ($_.Extension -in '.py', '.json', '.js', '.mjs', '.css', '.html', '.svg' -and $_.FullName -notmatch '__pycache__') -or
                    ($_.Extension -eq '.webp' -and $_.DirectoryName -eq (Join-Path $repo 'anima_webui\krea_defaults\covers')) } |
                ForEach-Object { $_.FullName.Substring($repo.Length + 1) }
        }
    }
    foreach ($required in @('static/atelier.svg','static/index.html','static/styles.css','static/modules/startup.mjs',
        'static/modules/startup-core.mjs','static/modules/artwork-edit.mjs','static/modules/artwork-preview-view.mjs',
        'static/modules/draft-recovery.mjs','static/modules/model-profiles.mjs','static/modules/artwork-details.mjs',
        'static/modules/single-drafts.mjs','static/modules/layout-versions.mjs','static/modules/artwork-links.mjs',
        'static/modules/batch-receipts.mjs','static/modules/resource-scans.mjs','static/modules/random-drafts.mjs','static/modules/pool-directory.mjs',
        'static/modules/metadata-fetch.mjs','static/modules/metadata-dialog.mjs','anima_webui/manager_metadata.py',
        'static/modules/motif-import.mjs','static/modules/entry-covers.mjs')) {
        if ($required -notin ($files -replace '\\','/')) { throw "Missing workbench resource: $required" }
    }
    foreach ($file in $files | Sort-Object -Unique) {
        $entry = $archive.CreateEntry($file.Replace('\', '/'), [System.IO.Compression.CompressionLevel]::Optimal)
        # Stable bytes keep the embedded workbench identity when only the launcher changes.
        $entry.LastWriteTime = [DateTimeOffset]::new(2000,1,1,0,0,0,[TimeSpan]::Zero)
        $target = $entry.Open()
        $source = [System.IO.File]::OpenRead((Join-Path $repo $file))
        try { $source.CopyTo($target) } finally { $source.Dispose(); $target.Dispose() }
    }
} finally { $archive.Dispose(); $stream.Dispose() }
$payloadHash = (Get-FileHash -LiteralPath $payload -Algorithm SHA256).Hash.ToLowerInvariant()
$buildInfo = [ordered]@{
    sourceCommit = $head
    sourceKind = $sourceKind
    sourceDirty = $sourceDirty
    sourceChanges = $changes
    version = $version
    packageFormat = 'single-exe-v1'
    payloadSha256 = $payloadHash
    builtAtUtc = [DateTime]::UtcNow.ToString('o')
    configuration = $Configuration
    runtimeIdentifier = 'win-x64'
    signed = [bool]$CertificateThumbprint
}
[System.IO.File]::WriteAllText((Join-Path $content 'build-info.json'), ($buildInfo | ConvertTo-Json -Depth 5) + "`n", [System.Text.UTF8Encoding]::new($false))
Copy-Item -LiteralPath (Join-Path $content 'build-info.json') -Destination (Join-Path $candidate 'build-info.json')
Copy-Item -LiteralPath (Join-Path $repo 'LICENSE') -Destination (Join-Path $content 'LICENSE')
Copy-Item -LiteralPath (Join-Path $repo 'launcher\README.md') -Destination (Join-Path $content 'README.md')
& (Join-Path $repo 'launcher\scripts\Prepare-DownloadTools.ps1') -BundleContentDirectory $content
if ($LASTEXITCODE -ne 0) { throw 'Cannot verify embedded download tools.' }
& $sdk restore (Join-Path $repo 'launcher\Anima.Launcher.Desktop\Anima.Launcher.Desktop.csproj') -r win-x64 -p:PublishReadyToRun=true --locked-mode --nologo
if ($LASTEXITCODE -ne 0) { throw 'Launcher restore failed.' }
& $python (Join-Path $repo 'launcher\scripts\export_notices.py') --assets (Join-Path $repo 'launcher\Anima.Launcher.Desktop\obj\project.assets.json') --output $content
if ($LASTEXITCODE -ne 0) { throw 'Cannot collect third-party license notices.' }
& $sdk publish (Join-Path $repo 'launcher\Anima.Launcher.Desktop\Anima.Launcher.Desktop.csproj') -c $Configuration -r win-x64 -p:PublishReadyToRun=true -o $staging --no-restore --nologo "-p:Version=$version" "-p:ModelProfilesPath=$profileExport" "-p:AnimaBundleContentDir=$content" "-p:AnimaPython=$python" '-p:ContinuousIntegrationBuild=true' '-p:DebugType=None' '-p:DebugSymbols=false' "-p:PathMap=$repo=/_/AnimaRandomStudio"
if ($LASTEXITCODE -ne 0) { throw 'Launcher publish failed; the incomplete candidate is retained for diagnosis.' }
$published = @(Get-LauncherPackageFiles $staging)
if ($published.Count -ne 1 -or $published[0].Relative -ne 'AnimaRandomStudio.exe') { throw 'Single-file publish must produce only AnimaRandomStudio.exe.' }
$exe = Join-Path $candidate 'AnimaRandomStudio.exe'
Copy-Item -LiteralPath $published[0].FullName -Destination $exe
if ($CertificateThumbprint) {
    $certificate = Get-Item "Cert:\CurrentUser\My\$CertificateThumbprint"
    $signature = Set-AuthenticodeSignature -FilePath $exe -Certificate $certificate -TimestampServer 'http://timestamp.digicert.com'
    if ($signature.Status -ne 'Valid') { throw "Signing failed: $($signature.StatusMessage)" }
}
$zipPath = Join-Path $candidate 'AnimaRandomStudio-portable-win-x64.zip'
$package = New-LauncherPackage -ExecutablePath $exe -ZipPath $zipPath
& (Join-Path $repo 'launcher\scripts\Build-LauncherInstaller.ps1') -SourceExe $exe -Version $version -OutputDirectory $candidate
$setup = Join-Path $candidate 'AnimaRandomStudio-Setup-win-x64.exe'
if ($CertificateThumbprint) {
    $signature = Set-AuthenticodeSignature -FilePath $setup -Certificate $certificate -TimestampServer 'http://timestamp.digicert.com'
    if ($signature.Status -ne 'Valid') { throw "Setup signing failed: $($signature.StatusMessage)" }
}
$sumLines = @($exe, $zipPath, $setup) | ForEach-Object { '{0}  {1}' -f (Get-FileHash -LiteralPath $_ -Algorithm SHA256).Hash.ToLowerInvariant(), [System.IO.Path]::GetFileName($_) }
[System.IO.File]::WriteAllText((Join-Path $candidate 'SHA256SUMS.txt'), ($sumLines -join "`n") + "`n", [System.Text.UTF8Encoding]::new($false))
$result = [ordered]@{ candidateDirectory = $candidate; launcher = $exe; archive = $zipPath; setup = $setup; sha256 = $package.Sha256; fileCount = 1; version = $version; sourceCommit = $head; sourceKind = $sourceKind; sourceDirty = $buildInfo.sourceDirty; payloadSha256 = $payloadHash }
[System.IO.File]::WriteAllText((Join-Path $candidate 'candidate.json'), ($result | ConvertTo-Json) + "`n", [System.Text.UTF8Encoding]::new($false))
& (Join-Path $repo 'launcher\scripts\Test-LauncherCandidate.ps1') -CandidateDirectory $candidate -ExpectedVersion $version
# Candidate verification saves its inventory and size report before removing its own extraction.
# Retain staging on any build/verification failure; only this successful build owns these paths.
Remove-LauncherCandidateTemporaryDirectory -CandidateDirectory $candidate -Path $staging
Remove-LauncherCandidateTemporaryDirectory -CandidateDirectory $candidate -Path $content
if ($InstallRootEntry) {
    & (Join-Path $repo 'launcher\scripts\Install-LauncherEntry.ps1') -CandidateDirectory $candidate -TargetDirectory $repo
}
if ($InstallShortcut) {
    $shortcutExe = if ($InstallRootEntry) { Join-Path $repo 'AnimaRandomStudio.exe' } else { $exe }
    $knownEntries = @(Join-Path $repo 'AnimaRandomStudio.exe')
    $stateDirectory = if ($env:ANIMA_LAUNCHER_HOME) { $env:ANIMA_LAUNCHER_HOME } else { Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'AnimaRandomStudio' }
    $statePath = Join-Path $stateDirectory 'launcher-updates\state.json'
    if (Test-Path -LiteralPath $statePath) {
        try { $knownEntries += @((Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json).entryPaths) }
        catch { Write-Warning 'Could not read existing launcher entries; only the current project entry will be migrated.' }
    }
    & (Join-Path $repo 'launcher\scripts\Install-LauncherShortcut.ps1') -ExecutablePath $shortcutExe -KnownEntryPaths $knownEntries
}
$result | ConvertTo-Json
