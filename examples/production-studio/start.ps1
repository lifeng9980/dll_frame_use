param(
    [string]$Python = "python",
    [string]$Workbench = (Join-Path $PSScriptRoot "../../../.."),
    [switch]$Demo,
    [string]$Package
)
$source = Join-Path $Workbench "src"
if (!(Test-Path (Join-Path $source "irworkbench/gui/clean_window.py"))) {
    throw "Specify -Workbench pointing to the clean-silx-ui checkout."
}
$previous = $env:PYTHONPATH
try {
    $env:PYTHONPATH = "$source;$previous"
    $arguments = @((Join-Path $PSScriptRoot "studio.py"))
    if ($Package) { $arguments += @("--run", $Package) }
    elseif ($Demo) { $arguments += @("--run", (Join-Path $PSScriptRoot "layout.json")) }
    if ($Demo) { $arguments += "--demo" }
    & $Python @arguments
    exit $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $previous
}
