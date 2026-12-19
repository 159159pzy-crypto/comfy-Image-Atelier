#Requires -Version 7.0
# Windows interactive acceptance for the 1.9 WinUI to 2.0 Avalonia handoff.
# Uses only portable copies, with no installer, service startup or user-state migration.
# Supply a private standalone Python 3.11.9 with the workbench dependencies. The
# default source is <EvidenceDirectory>\workbench-python\python.exe. Only a copy runs.
param(
    [Parameter(Mandatory)][string]$PreviousExecutable,
    [Parameter(Mandatory)][string]$CandidateExecutable,
    [Parameter(Mandatory)][string]$EvidenceDirectory,
    [string]$WorkbenchPython = ''
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$run = [IO.Path]::GetFullPath((Join-Path $EvidenceDirectory ('handoff-' + [Guid]::NewGuid().ToString('N'))))
if (!$WorkbenchPython) { $WorkbenchPython = Join-Path $EvidenceDirectory 'workbench-python\python.exe' }
$originalProcesses = @(Get-Process -Name AnimaRandomStudio -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id)
$startedAt = Get-Date
$trace = Join-Path $run 'actions.log'
function Write-Trace([string]$message) {
    $line = '{0:o} {1}' -f [DateTimeOffset]::Now, $message
    Add-Content -LiteralPath $trace -Value $line -Encoding utf8
    Write-Host $line
}
function Assert-IsolatedPath([string]$path) {
    $full = [IO.Path]::GetFullPath($path)
    if (!$full.StartsWith($run + '\', [StringComparison]::OrdinalIgnoreCase)) { throw "Unexpected path $full" }
}
function Copy-WorkbenchPython([string]$Source, [string]$Destination) {
    $exe = [IO.FileInfo]::new([IO.Path]::GetFullPath($Source))
    $from = $exe.Directory
    $to = [IO.Path]::GetFullPath($Destination)
    if ($exe.FullName -notmatch '^[A-Z]:\\' -or $to -notmatch '^[A-Z]:\\' -or
        !$exe.Exists -or $exe.Name -ne 'python.exe' -or !$from.Parent -or $from.Name -eq 'Scripts' -or
        (Test-Path -LiteralPath (Join-Path $from.FullName 'pyvenv.cfg')) -or
        !(Test-Path -LiteralPath (Join-Path $from.FullName 'python311.dll') -PathType Leaf) -or
        !(Test-Path -LiteralPath (Join-Path $from.FullName 'Lib\os.py') -PathType Leaf)) {
        throw 'Set -WorkbenchPython to a private standalone Python 3.11.9 with the workbench dependencies.'
    }
    if ((Test-Path -LiteralPath $to) -or $to.StartsWith($from.FullName + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'The runtime copy needs a fresh destination outside its source.'
    }
    foreach ($directory in $from, [IO.Directory]::GetParent($to)) {
        for ($parent = $directory; $parent; $parent = $parent.Parent) {
            if ($parent.Exists -and ($parent.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw "Unexpected directory link: $parent"
            }
        }
    }
    # Traverse one level at a time so a junction cannot redirect the copy.
    $pending = [Collections.Generic.Stack[IO.DirectoryInfo]]::new()
    $pending.Push($from)
    while ($pending.Count) {
        $directory = $pending.Pop()
        $target = Join-Path $to ([IO.Path]::GetRelativePath($from.FullName, $directory.FullName))
        $null = [IO.Directory]::CreateDirectory($target)
        foreach ($item in $directory.EnumerateFileSystemInfos()) {
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Unexpected runtime link: $item" }
            if ($item -is [IO.DirectoryInfo]) { $pending.Push($item) }
            else { [IO.File]::Copy($item.FullName, (Join-Path $target $item.Name), $false) }
        }
    }
    $copy = Join-Path $to 'python.exe'
    if ((Get-FileHash -LiteralPath $copy).Hash -ne (Get-FileHash -LiteralPath $exe.FullName).Hash) { throw 'Python copy verification failed.' }
    return $copy
}
function Set-IsolatedRuntime([Diagnostics.ProcessStartInfo]$Start, [string]$Temp) {
    Assert-IsolatedPath $Temp
    $null = [IO.Directory]::CreateDirectory($Temp)
    $Start.Environment['TEMP'] = $Start.Environment['TMP'] = $Temp
    foreach ($key in 'PYTHONHOME','PYTHONPATH','PYTHONUSERBASE','PYTHONSTARTUP','VIRTUAL_ENV') { $null = $Start.Environment.Remove($key) }
    foreach ($key in 'PYTHONNOUSERSITE','PYTHONDONTWRITEBYTECODE','PIP_NO_INDEX','UV_OFFLINE') { $Start.Environment[$key] = '1' }
}
function Assert-WorkbenchPython([string]$Path) {
    Assert-IsolatedPath $Path
    $probe = [Diagnostics.ProcessStartInfo]::new($Path)
    $probe.UseShellExecute = $false
    $probe.CreateNoWindow = $true
    $probe.WorkingDirectory = [IO.Path]::GetDirectoryName($Path)
    Set-IsolatedRuntime $probe (Join-Path $run 'probe-temp')
    $code = @'
import importlib.util, pathlib, sys
import aiohttp, multidict, PIL
root = pathlib.Path.cwd().resolve()
if (sys.version_info[:3] != (3, 11, 9) or pathlib.Path(sys.prefix).resolve() != root or
    pathlib.Path(sys.base_prefix).resolve() != root or importlib.util.find_spec("anima_webui") or
    any(not pathlib.Path(m.__file__).resolve().is_relative_to(root) for m in (aiohttp, multidict, PIL))):
    raise SystemExit("Expected a standalone workbench runtime without another installation of the app.")
'@
    foreach ($arg in '-I','-B','-c',$code) { $probe.ArgumentList.Add($arg) }
    $process = [Diagnostics.Process]::Start($probe)
    if (!$process.WaitForExit(30000)) { $process.Kill(); throw 'Private Python check timed out.' }
    if ($process.ExitCode -ne 0) { throw 'Private Python dependency check failed.' }
}
function Assert-CurrentPair([string]$Data, [string]$Sentinel) {
    $managed = Join-Path $Data '.atelier-pairs'
    $pointer = Join-Path $managed 'pair.json'
    if (!(Test-Path -LiteralPath $pointer) -or (Test-Path -LiteralPath (Join-Path $managed 'preparing.json'))) { throw 'Incomplete data pair.' }
    $pair = Get-Content -LiteralPath $pointer -Raw | ConvertFrom-Json
    if ($pair.format -ne 1 -or $pair.active -cne 'current' -or $pair.slot -cnotmatch '^[a-f0-9]{32}$' -or
        $pair.library_id -cnotmatch '^[a-f0-9]{32}$' -or $pair.creative_id -cnotmatch '^[a-f0-9]{32}$') { throw 'Invalid data pair.' }
    $slot = Join-Path $managed $pair.slot
    $current = Join-Path $slot 'current'
    $activated = Get-Content -LiteralPath (Join-Path $slot 'activated') -Raw | ConvertFrom-Json
    if ($activated.slot -cne $pair.slot -or (Get-FileHash -LiteralPath (Join-Path $slot 'verification.json')).Hash -ne $pair.verification -or
        !(Test-Path -LiteralPath (Join-Path $current 'history.sqlite3') -PathType Leaf) -or
        !(Test-Path -LiteralPath (Join-Path $current 'creative.sqlite3') -PathType Leaf) -or
        [IO.File]::ReadAllText((Join-Path $current '.history.sqlite3.atelier')) -cne "v1:$($pair.library_id)" -or
        [IO.File]::ReadAllText((Join-Path $current '.creative.sqlite3.atelier')) -cne "v1:$($pair.library_id):$($pair.creative_id)") {
        throw 'Data pair activation or library identities changed.'
    }
    foreach ($directory in $Data, (Join-Path $slot 'source'), $current) {
        if ([IO.File]::ReadAllText((Join-Path $directory 'retention-check.txt')) -cne $Sentinel) { throw 'Data pair lost the marker.' }
    }
    return $pair
}
function Copy-Portable([string]$path, [string]$version) {
    $inputFile = Get-Item -LiteralPath $path
    if ($inputFile.Name -ne 'AnimaRandomStudio.exe' -or $inputFile.VersionInfo.ProductVersion.Split('+')[0] -ne $version) {
        throw "Expected the $version portable launcher."
    }
    $target = Join-Path $run "$version\AnimaRandomStudio.exe"
    Assert-IsolatedPath $target
    $null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target))
    [IO.File]::Copy($inputFile.FullName, $target, $false)
    $hash = (Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($hash -ne (Get-FileHash -LiteralPath $inputFile.FullName -Algorithm SHA256).Hash) { throw 'Copy verification failed.' }
    return [pscustomobject]@{ Path = $target; Version = $version; Sha256 = $hash }
}
function Start-Portable($binary, [string[]]$options) {
    Assert-IsolatedPath $binary.Path
    Assert-IsolatedPath $state
    Assert-IsolatedPath $bundle
    $start = [Diagnostics.ProcessStartInfo]::new($binary.Path)
    $start.UseShellExecute = $false
    $start.WorkingDirectory = [IO.Path]::GetDirectoryName($binary.Path)
    $start.Environment['ANIMA_LAUNCHER_HOME'] = $state
    $start.Environment['DOTNET_BUNDLE_EXTRACT_BASE_DIR'] = $bundle
    $start.Environment['ATELIER_BATCH_STATE_DIR'] = Join-Path $scenarioRoot 'batch-state'
    Set-IsolatedRuntime $start (Join-Path $scenarioRoot 'temp')
    foreach ($option in $options) { $start.ArgumentList.Add($option) }
    return [Diagnostics.Process]::Start($start)
}
function Assert-Stopped($binary, [string]$label) {
    $report = Join-Path $scenarioRoot "$label.json"
    $statusProcess = Start-Portable $binary @('--installation-status', '--report', $report)
    if (!$statusProcess.WaitForExit(45000) -or $statusProcess.ExitCode -ne 0) { throw "Status failed: $label" }
    $status = Get-Content -LiteralPath $report -Raw | ConvertFrom-Json
    if ($status.stateDirectory -ne $state -or $status.executablePath -ne $binary.Path -or $status.version -ne $binary.Version -or
        $status.running -or $status.updateInProgress -or !$status.canInstall) { throw "Isolation check failed: $label" }
    Write-Trace "$label $($status.version) state=$state"
}
function Wait-PortableWindow([string]$path) {
    Assert-IsolatedPath $path
    $deadline = [DateTime]::UtcNow.AddSeconds(75)
    do {
        $windows = @(Get-Process -Name AnimaRandomStudio -ErrorAction SilentlyContinue | Where-Object {
            $_.Id -notin $originalProcesses -and $_.Path -eq $path -and $_.StartTime -ge $startedAt -and $_.MainWindowHandle -ne [IntPtr]::Zero
        })
        if ($windows.Count -gt 1) { throw 'Unexpected duplicate launcher windows.' }
        if ($windows.Count -eq 1) {
            $p = $windows[0]
            # The 1.9 WinUI process also owns input indicators with no title.
            # Select the visible, titled top-level window of this exact fixture PID.
            $condition = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::ProcessIdProperty, [int]$p.Id)
            $owners = @([Windows.Automation.AutomationElement]::RootElement.FindAll([Windows.Automation.TreeScope]::Children,$condition) | Where-Object {
                $_.Current.NativeWindowHandle -ne 0 -and $_.Current.ProcessId -eq $p.Id -and
                $_.Current.Name -like '*Comfy Image Atelier*' -and -not $_.Current.IsOffscreen
            })
            if ($owners.Count -gt 1) { throw 'Unexpected duplicate launcher windows.' }
            if ($owners.Count -eq 1) {
                $window = [Windows.Automation.AutomationElement]::FromHandle([IntPtr]$owners[0].Current.NativeWindowHandle)
                if ($p.HasExited -or $p.Path -ne $path -or !$window -or $window.Current.ProcessId -ne $p.Id -or $window.Current.Name -notlike '*Comfy Image Atelier*') {
                    throw 'Launcher window changed.'
                }
                Write-Trace "Window PID=$($p.Id) path=$path"
                return [pscustomobject]@{ Process = $p; Root = $window; Path = $path }
            }
        }
        Start-Sleep -Milliseconds 250
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "Window not found for $path"
}
function Invoke-WindowAction($window, [string]$name) {
    $condition = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::NameProperty, $name)
    $deadline = [DateTime]::UtcNow.AddSeconds(20)
    do {
        $element = $window.Root.FindAll([Windows.Automation.TreeScope]::Descendants, $condition) | Where-Object {
            $_.Current.ControlType.ProgrammaticName -in 'ControlType.Button','ControlType.MenuItem' -and $_.Current.IsEnabled
        } | Select-Object -First 1
        if ($element) {
            $p = $window.Process
            if ($p.HasExited -or $p.Id -in $originalProcesses -or $p.Path -ne $window.Path -or $element.Current.ProcessId -ne $p.Id) {
                throw 'UI automation target changed.'
            }
            Write-Trace "Invoke PID=$($p.Id) $name"
            $element.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
            return
        }
        Start-Sleep -Milliseconds 200
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "Action unavailable: $name"
}
function Exit-Portable($window) {
    Invoke-WindowAction $window '更多操作'
    Invoke-WindowAction $window '退出（保留服务）'
    if (!$window.Process.WaitForExit(35000)) { throw 'Exit with services retained did not finish.' }
}
function Assert-Settings($window, [string]$version) {
    Invoke-WindowAction $window '设置'
    $deadline = [DateTime]::UtcNow.AddSeconds(15)
    do {
        $controls = $window.Root.FindAll([Windows.Automation.TreeScope]::Descendants, [Windows.Automation.Condition]::TrueCondition)
        $names = @($controls | ForEach-Object { $_.Current.Name })
        # WinUI exposes its selected options through SelectionPattern. Avalonia includes them in the tree.
        foreach ($box in $controls | Where-Object { $_.Current.AutomationId -in 'VramModeBox','ThemeBox' }) {
            $selection = $null
            if ($box.TryGetCurrentPattern([Windows.Automation.SelectionPattern]::Pattern, [ref]$selection)) {
                $names += @($selection.Current.GetSelection() | ForEach-Object { $_.Current.Name })
            }
        }
        if ("当前版本 $version" -in $names -and '仅手动检查' -in $names -and '深色' -in $names -and '仅 CPU（较慢）' -in $names) {
            Write-Trace "Settings confirmed version=$version theme=dark CPU manual-check"
            return
        }
        Start-Sleep -Milliseconds 300
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "Unexpected settings after switching to $version"
}
function Get-TestPort {
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    try { $listener.Start(); return $listener.LocalEndpoint.Port }
    finally { $listener.Stop() }
}
if (Test-Path -LiteralPath $run) { throw 'Evidence folder must be new.' }
$python = Copy-WorkbenchPython $WorkbenchPython (Join-Path $run 'python')
Assert-WorkbenchPython $python
$pythonHash = (Get-FileHash -LiteralPath $python).Hash
$previous = Copy-Portable $PreviousExecutable '1.9.0'
$candidate = Copy-Portable $CandidateExecutable '2.0.0'
Write-Trace "Evidence directory $run"
Write-Trace "Private standalone Python 3.11.9 SHA256=$pythonHash"
foreach ($scenario in 'upgrade','rollback','missing-runtime') {
    $scenarioRoot = Join-Path $run $scenario
    if (Test-Path -LiteralPath $scenarioRoot) { throw 'Scenario directory must be new.' }
    $state = Join-Path $scenarioRoot 'state'
    $bundle = Join-Path $scenarioRoot 'bundle'
    $data = Join-Path $state 'data'
    $null = [IO.Directory]::CreateDirectory($data)
    $config = Join-Path $state 'launcher.json'
    $marker = Join-Path $data 'retention-check.txt'
    $sentinel = [Guid]::NewGuid().ToString('N')
    [IO.File]::WriteAllText($marker, $sentinel)
    $comfyPort = Get-TestPort
    do { $webPort = Get-TestPort } while ($webPort -eq $comfyPort)
    # Deferring the first selection is valid only for empty data. The 1.9
    # wizard saves its draft on "later" without preparing any runtime itself.
    $configuredPython = if ($scenario -eq 'missing-runtime') { '' } else { $python }
    [ordered]@{
        schemaVersion = 1; startOnLaunch = $false; autoCheckUpdates = $false
        comfyPort = $comfyPort; webPort = $webPort; theme = 'dark'; networkMode = 'direct'
        dataDir = $data; comfyArguments = @('--cpu'); launchArgumentsConfigured = $true
        python = $configuredPython; pythonExplicit = [bool]$configuredPython
    } | ConvertTo-Json | Set-Content -LiteralPath $config -Encoding utf8
    Assert-Stopped $previous 'previous-status'
    Assert-Stopped $candidate 'candidate-status'
    $entry = Start-Portable $previous @('--show')
    $oldWindow = Wait-PortableWindow $previous.Path
    if ($entry.Id -ne $oldWindow.Process.Id) { throw 'Previous launcher was not the expected isolated copy.' }
    Invoke-WindowAction $oldWindow '稍后设置'
    Exit-Portable $oldWindow
    Assert-Stopped $previous 'previous-exited'
    # Use the actual runtime defaults, snapshot and fully serialized schema written by the old WinUI wizard.
    $draft = (Get-Content -LiteralPath (Join-Path $state 'onboarding.json') -Raw | ConvertFrom-Json).draft
    if (!$draft.appRoot.StartsWith("$state\versions\1.9.0-") -or $draft.startOnLaunch -or $draft.autoCheckUpdates -or
        $draft.python -ne $configuredPython -or $draft.pythonExplicit -ne [bool]$configuredPython -or
        $draft.dataDir -ne $data -or $draft.comfyRoot -or $draft.webPort -ne $webPort) { throw 'Unexpected previous configuration.' }
    $draft | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath $config -Encoding utf8
    Copy-Item -LiteralPath $config -Destination (Join-Path $scenarioRoot 'before.json')
    $updates = Join-Path $state 'launcher-updates'
    $expected = if ($scenario -eq 'upgrade') { $candidate } else { $previous }
    $expectedPath = Join-Path $updates "$($expected.Version)-$($expected.Sha256.Substring(0,16))\AnimaRandomStudio.exe"
    $blocker = $null
    try {
        if ($scenario -eq 'rollback') {
            # Only this fresh test store is inaccessible. The EXEs, transaction and snapshot are unmodified.
            $blocker = [IO.File]::Open((Join-Path $state 'launcher-v2.sqlite.lock'), 'CreateNew', 'ReadWrite', 'None')
        }
        $entry = Start-Portable $candidate @('--show')
        if (!$entry.WaitForExit(60000) -or $entry.ExitCode -ne 0) { throw 'Candidate handoff failed.' }
        $window = Wait-PortableWindow $expectedPath
        $deadline = [DateTime]::UtcNow.AddSeconds(45)
        do {
            $store = Get-Content -LiteralPath (Join-Path $updates 'state.json') -Raw | ConvertFrom-Json
            if (!$store.pendingTransactionId) { break }
            Start-Sleep -Milliseconds 250
        } while ([DateTime]::UtcNow -lt $deadline)
    } finally {
        if ($blocker) { $blocker.Dispose() }
    }
    try { Assert-Settings $window $expected.Version } finally { Exit-Portable $window }
    Assert-Stopped $expected 'after-exit'
    $transactions = @(Get-ChildItem -LiteralPath (Join-Path $updates 'transactions') -Filter '*.json')
    if ($transactions.Count -ne 1) { throw 'Unexpected transaction count.' }
    $transaction = Get-Content -LiteralPath $transactions[0].FullName -Raw | ConvertFrom-Json
    if ($store.pendingTransactionId -or $store.active.executable -ne $expectedPath -or $store.active.sha256 -ne $expected.Sha256 -or
        (Get-FileHash -LiteralPath $expectedPath).Hash -ne $expected.Sha256 -or $transaction.candidate.sha256 -ne $candidate.Sha256 -or
        $transaction.previous.sha256 -ne $previous.Sha256 -or $transaction.workbenchWasRunning) { throw 'Unexpected handoff state.' }
    $saved = Get-Content -LiteralPath $config -Raw | ConvertFrom-Json
    if ($saved.webPort -ne $webPort -or $saved.comfyPort -ne $comfyPort -or $saved.dataDir -ne $data -or
        $saved.python -ne $configuredPython -or $saved.pythonExplicit -ne [bool]$configuredPython -or $saved.comfyRoot -or
        $saved.startOnLaunch -or $saved.autoCheckUpdates -or $saved.theme -ne 'dark' -or $saved.networkMode -ne 'direct' -or
        ($saved.comfyArguments -join ' ') -ne '--cpu' -or [IO.File]::ReadAllText($marker) -ne $sentinel -or
        !$saved.appRoot.StartsWith("$state\versions\$($expected.Version)-") -or !(Test-Path -LiteralPath (Join-Path $saved.appRoot 'run.py'))) {
        throw 'Configuration or data did not survive the handoff.'
    }
    $pair = $null
    if ($scenario -eq 'upgrade') {
        $snapshot = Get-Content -LiteralPath (Join-Path $state 'launcher.previous.json') -Raw | ConvertFrom-Json
        if ($transaction.phase -ne 'committed' -or $store.previous.sha256 -ne $previous.Sha256 -or
            $snapshot.python -ne $python -or $snapshot.appRoot -ne $draft.appRoot) {
            throw 'Update did not commit and retain the old snapshot.'
        }
        $pair = Assert-CurrentPair $data $sentinel
    } elseif ($transaction.phase -ne 'failed' -or $candidate.Sha256 -notin $store.failed.sha256 -or
              $saved.appRoot -ne $draft.appRoot -or !$transaction.error) { throw 'Failure did not roll back.' }
    elseif ($scenario -eq 'missing-runtime' -and $transaction.error -notlike '*尚未准备可核对已有资料的工作台运行时*') {
        throw "Missing-runtime failure was not the expected data guard: $($transaction.error)"
    }

    # Launch the opposite entry. A committed upgrade forwards to 2.0. A failed upgrade stays on 1.9.
    $otherEntry = if ($scenario -eq 'upgrade') { $previous } else { $candidate }
    $entry = Start-Portable $otherEntry @('--show')
    $reopened = Wait-PortableWindow $expectedPath
    try { Assert-Settings $reopened $expected.Version } finally { Exit-Portable $reopened }
    Assert-Stopped $otherEntry 'route-exited'
    if ([IO.File]::ReadAllText($marker) -cne $sentinel -or (Get-FileHash -LiteralPath $python).Hash -ne $pythonHash) {
        throw 'Reopening the launcher changed the marker or interpreter.'
    }
    if ($pair) {
        $reopenedPair = Assert-CurrentPair $data $sentinel
        if ($pair.slot -cne $reopenedPair.slot -or $pair.verification -cne $reopenedPair.verification) { throw 'Relaunch changed the active data pair.' }
    } elseif (Test-Path -LiteralPath (Join-Path $data '.atelier-pairs')) { throw 'Failed startup unexpectedly migrated data.' }
    [ordered]@{
        scenario = $scenario; phase = $transaction.phase; error = $transaction.error
        python = $configuredPython; pair = $pair
        active = $store.active; previous = $store.previous; configPreserved = $true; dataMarkerPreserved = $true
        switchedPid = $window.Process.Id; routedPid = $reopened.Process.Id; serviceWasRunning = $transaction.workbenchWasRunning
        entry = $otherEntry.Path; appRoot = $saved.appRoot
    } | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $scenarioRoot 'evidence.json') -Encoding utf8
    Write-Trace "$scenario passed: $($transaction.phase), active $($store.active.version)"
}
