#requires -Version 7.2
<#
.SYNOPSIS
在新目录中复制两种已有 ComfyUI 布局，实测导入、补齐、进程中断与回退。
.DESCRIPTION
需要 Windows、Git、.NET 10 SDK、可工作的独立 .venv 和绘世整合包。
默认使用 CPU，不复制模型、工作流、用户设置或原仓库历史，不下载模型。
独立工作台首次运行可能需要联网获取已固定的 Python 及其依赖。
请仅使用可信的源环境。建议预留 60 GB 空间，所有副本、备份和分阶段日志保留在新目录中。
主程序和节点更新用本地 Git 提交，不访问上游，不更新源环境。
.EXAMPLE
pwsh -File .\launcher\scripts\Test-ExternalEnvironments.ps1 -StandaloneRoot F:\comfyui -AkiPackageRoot E:\ComfyUI-aki-v3.2 -Destination E:\AtelierAcceptance\new-run
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$StandaloneRoot,
    [Parameter(Mandatory)][string]$AkiPackageRoot,
    [Parameter(Mandatory)][string]$Destination
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false  # robocopy 0..7 and the intentional crash are expected
if (-not $IsWindows) { throw '此测试需要 Windows。' }
Get-Command dotnet.exe, git.exe, robocopy.exe -CommandType Application | Out-Null
$repo = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))

function Assert-LocalDirectoryPath([string]$Path) {
    if ($Path -notmatch '^[a-zA-Z]:\\') { throw "必须指定本地路径 $Path" }
    for ($info = [IO.DirectoryInfo]::new($Path); $null -ne $info; $info = $info.Parent) {
        if ($null -ne $info.LinkTarget -or ($info.Exists -and ($info.Attributes -band [IO.FileAttributes]::ReparsePoint))) {
            throw "隔离副本不接受重定向目录 $info"
        }
    }
}

function Copy-AcceptanceTree([string]$Source, [string]$Target) {
    Assert-LocalDirectoryPath $Source
    & robocopy.exe $Source $Target /E /XJ /MT:8 /R:1 /W:1 /NFL /NDL /NJH /NJS /NP /XF *.pyc *.log .env '_anima_workbench_editable.pth' '__editable__*' '*.safetensors' '*.ckpt' /XD __pycache__ .git | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "复制失败 $Source，robocopy $LASTEXITCODE" }
}

function Get-SourceSnapshot([string]$Root) {
    $options = [IO.EnumerationOptions]::new()
    $options.RecurseSubdirectories = $true
    $options.AttributesToSkip = [IO.FileAttributes]::ReparsePoint
    $options.IgnoreInaccessible = $false
    $directory = [IO.DirectoryInfo]::new($Root)
    $rows = [Collections.Generic.List[string]]::new()
    foreach ($entry in $directory.EnumerateFileSystemInfos('*', $options)) {
        $length = if ($entry -is [IO.FileInfo]) { $entry.Length } else { 0 }
        $rows.Add("$($entry.FullName)|$length|$($entry.LastWriteTimeUtc.Ticks)|$($entry.CreationTimeUtc.Ticks)")
    }
    $rows.Sort([StringComparer]::Ordinal)
    $bytes = [Text.Encoding]::UTF8.GetBytes([string]::Join([Environment]::NewLine, $rows))
    [pscustomobject]@{
        Path = $Root
        Entries = $rows.Count
        MetadataSHA256 = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($bytes))
    }
}

function New-IsolatedLayout($Layout) {
    $package = Join-Path $dest $Layout.Package
    $root = if ($Layout.Name -eq 'aki') { Join-Path $package 'ComfyUI' } else { $package }
    [IO.Directory]::CreateDirectory($root) | Out-Null
    if ($Layout.Name -eq 'aki') {
        foreach ($file in '.app_path', '绘世启动器.exe') {
            $source = Join-Path $Layout.Base $file
            if (Test-Path -LiteralPath $source -PathType Leaf) { Copy-Item -LiteralPath $source -Destination $package }
        }
    }
    Get-ChildItem -LiteralPath $Layout.Source -File | Where-Object {
        $_.Extension -eq '.py' -or $_.Name -in @('requirements.txt','alembic.ini','pyproject.toml','manager_requirements.txt')
    } | ForEach-Object { Copy-Item -LiteralPath $_.FullName -Destination $root }
    foreach ($folder in 'alembic_db','api_server','app','blueprints','comfy','comfy_api','comfy_api_nodes','comfy_config','comfy_execution','comfy_extras','middleware','utils','web') {
        $src = Join-Path $Layout.Source $folder
        if (Test-Path -LiteralPath $src -PathType Container) { Copy-AcceptanceTree $src (Join-Path $root $folder) }
    }
    foreach ($empty in 'input','output','user','models','custom_nodes','temp') {
        [IO.Directory]::CreateDirectory((Join-Path $root $empty)) | Out-Null
    }
    foreach ($file in '__init__.py','prestartup_script.py') {
        $src = Join-Path $Layout.Source "custom_nodes\ComfyUI-Manager\$file"
        if (Test-Path -LiteralPath $src -PathType Leaf) {
            $manager = [IO.Directory]::CreateDirectory((Join-Path $root 'custom_nodes\ComfyUI-Manager'))
            Copy-Item -LiteralPath $src -Destination $manager.FullName
        }
    }
    Copy-AcceptanceTree (Join-Path $Layout.Base $Layout.Runtime) (Join-Path $package $Layout.Runtime)
    $archive = Join-Path $repo 'tools\download-tools\python-npm-verified.tar.gz'
    $artifact = (Get-Content -LiteralPath (Join-Path $repo 'launcher\manifests\python-runtime.json') -Raw | ConvertFrom-Json).artifact
    if ((Test-Path -LiteralPath $archive) -and (Get-FileHash -LiteralPath $archive).Hash -eq $artifact.sha256) {
        $cache = [IO.Directory]::CreateDirectory((Join-Path $dest "maintenance-$($Layout.Name)\workbench-runtime\cache\artifacts\$($artifact.sha256)"))
        Copy-Item -LiteralPath $archive -Destination (Join-Path $cache.FullName $artifact.fileName)
    }
    Write-Host "已创建独立副本 $package"
}

$dest = [IO.Path]::TrimEndingDirectorySeparator($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Destination))
Assert-LocalDirectoryPath $dest
if (Test-Path -LiteralPath $dest) { throw "请指定未使用的新目录 $dest" }
$standalone = (Get-Item -LiteralPath $StandaloneRoot).FullName
$aki = (Get-Item -LiteralPath $AkiPackageRoot).FullName
foreach ($source in $standalone, $aki, $repo) {
    Assert-LocalDirectoryPath $source
    if ($dest.StartsWith([IO.Path]::TrimEndingDirectorySeparator($source) + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw "副本必须位于源目录之外 $source"
    }
}
if (-not (Test-Path -LiteralPath (Join-Path $aki 'ComfyUI\main.py'))) {
    $packages = @(Get-ChildItem -LiteralPath $aki -Directory | Where-Object {
        (Test-Path -LiteralPath (Join-Path $_.FullName 'ComfyUI\main.py')) -and (Test-Path -LiteralPath (Join-Path $_.FullName 'python\python.exe'))
    })
    if ($packages.Count -ne 1) { throw '请选择单个含 ComfyUI 与 python 目录的整合包。' }
    $aki = $packages[0].FullName
}
$layouts = @(
    @{ Name='standalone'; Package='standalone'; Base=$standalone; Source=$standalone; Runtime='.venv'; Python='.venv\Scripts\python.exe' }
    @{ Name='aki'; Package='aki\ComfyUI-aki-v3.2'; Base=$aki; Source=(Join-Path $aki 'ComfyUI'); Runtime='python'; Python='python\python.exe' }
)
foreach ($layout in $layouts) {
    Assert-LocalDirectoryPath $layout.Source
    foreach ($file in 'main.py','requirements.txt','manager_requirements.txt') {
        if (-not (Test-Path -LiteralPath (Join-Path $layout.Source $file))) { throw "缺少 $($layout.Name) 文件 $file" }
    }
    if (-not (Test-Path -LiteralPath (Join-Path $layout.Base $layout.Python))) { throw "未找到 $($layout.Name) Python" }
}
$project = Join-Path $PSScriptRoot 'ExternalAcceptance\ExternalAcceptance.csproj'
& dotnet.exe build $project -c Release --nologo
if ($LASTEXITCODE -ne 0) { throw '无法构建验收程序。' }
$runner = Join-Path $PSScriptRoot 'ExternalAcceptance\bin\Release\net10.0\Anima.Launcher.ExternalAcceptance.dll'
New-Item -ItemType Directory -Path $dest | Out-Null
Set-Content -LiteralPath (Join-Path $dest '.atelier-acceptance') -Value $dest -Encoding utf8
$before = @($layouts | ForEach-Object { Get-SourceSnapshot $_.Base })
try {
    foreach ($layout in $layouts) {
        New-IsolatedLayout $layout
        $name = $layout.Name
        foreach ($phase in 'import','repair','wheel','interrupt','recover','update','nodes') {
            $log = Join-Path $dest "$phase-$name.log"
            & dotnet.exe $runner $repo $dest $name $phase 2>&1 | Tee-Object -FilePath $log
            $expected = if ($phase -eq 'interrupt') { 61 } else { 0 }
            if ($LASTEXITCODE -ne $expected) { throw "验收失败，详见 $log" }
        }
    }
}
finally {
    $after = @($layouts | ForEach-Object { Get-SourceSnapshot $_.Base })
    $report = Join-Path $dest 'original-readonly-audit.json'
    @{ Before=$before; After=$after } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $report -Encoding utf8
    if (Compare-Object $before $after -Property Path,Entries,MetadataSHA256) {
        throw "验收期间源目录元数据发生变化，请核对是否有其他程序同时写入。详见 $report"
    }
}
Write-Host "两种布局均已通过，副本和日志位于 $dest"
