#Requires -Version 7.0
# Run after capturing both revisions with ANIMA_UI_TEST_ARTIFACTS set to separate directories.
param(
    [Parameter(Mandatory)][string]$Before,
    [Parameter(Mandatory)][string]$After
)

$ErrorActionPreference = 'Stop'
$baseline = @(Get-ChildItem -LiteralPath $Before -Filter '*.json' -File)
if (!$baseline.Count) { throw "No layout snapshots found in $Before" }
if ((Resolve-Path -LiteralPath $Before).Path -eq (Resolve-Path -LiteralPath $After).Path) {
    throw 'Snapshots must come from separate directories.'
}

$errorsFound = [System.Collections.Generic.List[string]]::new()
$additions = [System.Collections.Generic.List[string]]::new()
$checked = 0
$maxDelta = 0.0
foreach ($file in $baseline) {
    $candidate = Join-Path $After $file.Name
    if (!(Test-Path -LiteralPath $candidate -PathType Leaf)) {
        $errorsFound.Add("Missing snapshot $candidate")
        continue
    }
    foreach ($folder in $Before, $After) {
        $png = Join-Path $folder ($file.BaseName + '.png')
        if (!(Test-Path -LiteralPath $png -PathType Leaf)) { $errorsFound.Add("Missing frame $png") }
    }
    $old = Get-Content -LiteralPath $file.FullName -Raw | ConvertFrom-Json -AsHashtable
    $new = Get-Content -LiteralPath $candidate -Raw | ConvertFrom-Json -AsHashtable
    foreach ($key in $new.Keys) {
        if (!$old.Contains($key)) { $additions.Add($key) }
    }
    foreach ($key in $old.Keys) {
        $label = "$($file.BaseName) $key"
        if (!$new.Contains($key)) {
            $errorsFound.Add("$label missing")
            continue
        }
        $checked++
        foreach ($property in 'X', 'Y', 'Width', 'Height') {
            $from = $old[$key][$property]
            $to = $new[$key][$property]
            if ($null -eq $from -or $null -eq $to) {
                $errorsFound.Add("$label missing $property")
                continue
            }
            $delta = [Math]::Abs([double]$to - [double]$from)
            $maxDelta = [Math]::Max($maxDelta, $delta)
            if ($delta -gt 1.000001) { $errorsFound.Add("$label $property changed from $from to $to DIP") }
        }
    }
}

Write-Output "$($baseline.Count) snapshots, $checked control bounds, maximum difference $maxDelta DIP"
$additions | Group-Object | ForEach-Object { Write-Output "Added $($_.Name) in $($_.Count) snapshots" }
if ($errorsFound.Count) { throw ($errorsFound -join [Environment]::NewLine) }
