#Requires -Version 7.0
# Fast, offline checks. Do not start an installer, a launcher, or a Python process.
param([Parameter(Mandatory)][string]$EvidenceDirectory)
$ErrorActionPreference = 'Stop'
$root = Join-Path ([IO.Path]::GetFullPath($EvidenceDirectory)) ('guards-' + [Guid]::NewGuid().ToString('N'))
if (Test-Path -LiteralPath $root) { throw 'Expected a new fixture directory.' }
$null = [IO.Directory]::CreateDirectory($root)

# Load only pure guard functions. Dot-sourcing either acceptance script would run it.
foreach ($script in 'Test-LauncherInstaller.ps1','Test-LauncherUpgrade.ps1') {
    $errors = $null
    $ast = [Management.Automation.Language.Parser]::ParseFile((Join-Path $PSScriptRoot $script), [ref]$null, [ref]$errors)
    if ($errors) { throw $errors[0] }
    foreach ($statement in $ast.EndBlock.Statements) {
        if ($statement -is [Management.Automation.Language.FunctionDefinitionAst] -and
            $statement.Name -in 'Assert-TargetsUnused','Invoke-WithTestState','Copy-WorkbenchPython','Assert-CurrentPair',
                                'Set-IsolatedRuntime','Assert-IsolatedPath') {
            . ([scriptblock]::Create($statement.Extent.Text))
        }
    }
}
function Expect-Blocked([scriptblock]$Action, [string]$Message) {
    try { & $Action }
    catch { if ($_.Exception.Message -notlike "*$Message*") { throw }; return }
    throw "Operation unexpectedly allowed, expected: $Message"
}

$iss = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot '..\installer\AnimaRandomStudio.iss')
$icons = @(($iss -split '\[Icons\]')[1].Split('[')[0] -split '\r?\n' | Where-Object { $_ -match '^Name:' })
if ($icons.Count -ne 2 -or ($icons | Where-Object { $_ -notmatch 'Check: CanCreateShortcut' }) -or
    $iss -notmatch 'not FileExists\(Path\) and not DirExists\(Path\)' -or $iss -notmatch "String\(Link\.Arguments\) = ''" -or
    $iss -notmatch 'OwnsShortcut\(NewPath\)' -or $iss -notmatch 'OwnsShortcut\(OldPath\)') {
    throw 'A foreign replacement can be overwritten or cause deletion of the working legacy link.'
}
if ($iss -notmatch '\{app\}\\qa-programs' -or $iss -notmatch '\{app\}\\qa-desktop') { throw 'Shell folders are not isolated.' }

$state = Join-Path $root 'state.json'
$other = Join-Path $root 'other'
Assert-TargetsUnused @($state, $other)
[IO.File]::WriteAllText($state, 'foreign')
Expect-Blocked { Assert-TargetsUnused @($other, $state) } 'already exists'
Expect-Blocked { Invoke-WithTestState $state 'test' {} } 'already exists'
if ([IO.File]::ReadAllText($state) -ne 'foreign') { throw 'An existing file was changed.' }
Expect-Blocked { Invoke-WithTestState $other 'test' { throw 'simulated failure' } } 'simulated failure'
if (Test-Path -LiteralPath $other) { throw 'Owned fixture was not removed on failure.' }
Expect-Blocked { Invoke-WithTestState $other 'test' { [IO.File]::WriteAllText($other, 'replaced') } } 'changed'
if ([IO.File]::ReadAllText($other) -ne 'replaced') { throw 'A replacement file was removed.' }

$python = Join-Path $root 'runtime\python.exe'
$copy = Join-Path $root 'copy'
$null = [IO.Directory]::CreateDirectory((Join-Path $root 'runtime\Lib'))
foreach ($item in 'python.exe','python311.dll','Lib\os.py','pyvenv.cfg') {
    [IO.File]::WriteAllText((Join-Path $root "runtime\$item"), 'inert')
}
Expect-Blocked { Copy-WorkbenchPython $python $copy } 'standalone'
if (Test-Path -LiteralPath $copy) { throw 'A virtual environment was copied.' }
$from = Join-Path $root 'standalone'
$null = [IO.Directory]::CreateDirectory((Join-Path $from 'Lib'))
foreach ($item in 'python.exe','python311.dll','Lib\os.py') {
    [IO.File]::WriteAllText((Join-Path $from $item), "placeholder-$item")
}
$inputPython = Join-Path $from 'python.exe'
Expect-Blocked { Copy-WorkbenchPython $inputPython (Join-Path $from 'child') } 'outside its source'
$private = Copy-WorkbenchPython $inputPython $copy
Expect-Blocked { Copy-WorkbenchPython $inputPython $copy } 'fresh destination'
[IO.File]::WriteAllText((Join-Path $copy 'Lib\os.py'), 'different')
if ($private -ne (Join-Path $copy 'python.exe') -or [IO.File]::ReadAllText((Join-Path $from 'Lib\os.py')) -ne 'placeholder-Lib\os.py') {
    throw 'Runtime copy did not isolate writes.'
}
$run = $root
$start = [Diagnostics.ProcessStartInfo]::new()
$start.Environment['PYTHONPATH'] = 'foreign'
Set-IsolatedRuntime $start (Join-Path $root 'temp')
if ($start.Environment.ContainsKey('PYTHONPATH') -or $start.Environment['PYTHONNOUSERSITE'] -ne '1' -or
    $start.Environment['TEMP'] -ne (Join-Path $root 'temp') -or $start.Environment['TMP'] -ne $start.Environment['TEMP']) {
    throw 'A child can inherit external Python settings or a shared temp path.'
}
Expect-Blocked { Set-IsolatedRuntime $start $EvidenceDirectory } 'unexpected path'

$pair = Join-Path $root '.atelier-pairs'
Expect-Blocked { Assert-CurrentPair $root } 'pair'
$null = [IO.Directory]::CreateDirectory($pair)
[IO.File]::WriteAllText((Join-Path $pair 'pair.json'), '{"active":"current"}')
Expect-Blocked { Assert-CurrentPair $root } 'pair'
$record = @{
    format = 1; active = 'current'; slot = '1' * 32; library_id = '2' * 32; creative_id = '3' * 32
}
$slot = Join-Path $pair $record.slot
$current = Join-Path $slot 'current'
foreach ($directory in $root, (Join-Path $slot 'source'), $current) {
    $null = [IO.Directory]::CreateDirectory($directory)
    [IO.File]::WriteAllText((Join-Path $directory 'retention-check.txt'), 'test')
}
foreach ($file in 'history.sqlite3','creative.sqlite3') { [IO.File]::WriteAllText((Join-Path $current $file), 'placeholder') }
[IO.File]::WriteAllText((Join-Path $current '.history.sqlite3.atelier'), "v1:$($record.library_id)")
[IO.File]::WriteAllText((Join-Path $current '.creative.sqlite3.atelier'), "v1:$($record.library_id):$($record.creative_id)")
[IO.File]::WriteAllText((Join-Path $slot 'activated'), (@{slot = $record.slot} | ConvertTo-Json))
[IO.File]::WriteAllText((Join-Path $slot 'verification.json'), '{}')
$record.verification = (Get-FileHash -LiteralPath (Join-Path $slot 'verification.json')).Hash
[IO.File]::WriteAllText((Join-Path $pair 'pair.json'), ($record | ConvertTo-Json))
if ((Assert-CurrentPair $root 'test').slot -cne $record.slot) { throw 'Unexpected active slot.' }
Expect-Blocked { Assert-CurrentPair $root 'incorrect' } 'marker'
[IO.File]::WriteAllText((Join-Path $current '.creative.sqlite3.atelier'), 'changed')
Expect-Blocked { Assert-CurrentPair $root 'test' } 'identities'
Write-Output "PASS: isolated installer and upgrade guards ($root)"
