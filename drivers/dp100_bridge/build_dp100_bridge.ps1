param(
    [string]$Configuration = "Release",
    [string]$SdkDir = ""
)

$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$sdkHeaderName = "IR_power_driver_abi.h"

# Resolve an installed IR SDK prefix: the directory that owns ``include\IR_power_driver_abi.h``.
# Accepts a prefix, a library dir (<prefix>\bin) and the CMake package layouts
# (<archive>\cmake, <prefix>\lib\cmake\IRSDK) by walking up to three ancestors.
function Resolve-SdkRoot([string]$Candidate) {
    if ([string]::IsNullOrWhiteSpace($Candidate)) { return $null }
    $probe = $Candidate
    for ($depth = 0; $depth -le 3; $depth++) {
        if ([string]::IsNullOrWhiteSpace($probe)) { break }
        $header = Join-Path $probe "include\$sdkHeaderName"
        if (Test-Path -LiteralPath $header -PathType Leaf) {
            return (Resolve-Path -LiteralPath $probe).Path
        }
        $parent = Split-Path -Parent $probe
        if (-not $parent -or $parent -eq $probe) { break }
        $probe = $parent
    }
    return $null
}

$candidates = New-Object System.Collections.Generic.List[string]
if (-not [string]::IsNullOrWhiteSpace($SdkDir)) {
    $candidates.Add("-SdkDir '$SdkDir'")
}
foreach ($variable in @("IRSDK_DIR", "IR_SDK_ROOT")) {
    $value = [Environment]::GetEnvironmentVariable($variable)
    if (-not [string]::IsNullOrWhiteSpace($value)) {
        $candidates.Add("`$env:$variable='$value'")
    }
}

$sdkRoot = $null
if (-not [string]::IsNullOrWhiteSpace($SdkDir)) {
    # An explicit -SdkDir is authoritative: never silently fall back to the environment when the
    # caller named a directory, because that would link the bridge against a different SDK.
    $sdkRoot = Resolve-SdkRoot $SdkDir
    if (-not $sdkRoot) {
        throw @"
-SdkDir '$SdkDir' does not contain include\$sdkHeaderName.
Point -SdkDir at an installed IR SDK prefix (the directory that contains
include\IR_power_driver_abi.h, e.g. ...\irsdk_stage_1_8_0).
The environment (`$env:IRSDK_DIR / `$env:IR_SDK_ROOT) is intentionally ignored when -SdkDir is given.
"@
    }
}
if (-not $sdkRoot) {
    foreach ($variable in @("IRSDK_DIR", "IR_SDK_ROOT")) {
        $value = [Environment]::GetEnvironmentVariable($variable)
        if ([string]::IsNullOrWhiteSpace($value)) { continue }
        $sdkRoot = Resolve-SdkRoot $value
        if ($sdkRoot) { break }
    }
}

if (-not $sdkRoot) {
    $checked = if ($candidates.Count -gt 0) { $candidates -join "; " } else { "<none: no -SdkDir and no IRSDK_DIR / IR_SDK_ROOT set>" }
    throw @"
IR SDK headers not found: include\$sdkHeaderName is missing.
Pass -SdkDir <sdk-prefix> or set `$env:IRSDK_DIR / `$env:IR_SDK_ROOT to an installed IR SDK prefix
(the directory that contains include\IR_power_driver_abi.h, e.g. the staged prefix
 ...\irsdk_stage_1_8_0 or <build-release>\install).
Checked: $checked
"@
}

$sdkInclude = Join-Path $sdkRoot "include"

$outDir = Join-Path $scriptDir ("build-" + $Configuration.ToLowerInvariant())
New-Item -ItemType Directory -Force -Path $outDir | Out-Null

$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
if (-not (Test-Path $vswhere)) {
    throw "vswhere.exe not found at $vswhere"
}
$vsInstall = & $vswhere -latest -products * -property installationPath | Select-Object -First 1
if (-not $vsInstall) {
    throw "Visual Studio installation not found"
}
$vcvars = Join-Path $vsInstall "VC\Auxiliary\Build\vcvars64.bat"
if (-not (Test-Path $vcvars)) {
    throw "vcvars64.bat not found at $vcvars"
}

$optFlag = if ($Configuration -eq "Debug") { "/Od /Zi" } else { "/O2" }
$crtFlag = if ($Configuration -eq "Debug") { "/MDd" } else { "/MD" }

Write-Host "IR SDK root: $sdkRoot"
Write-Host "Include dir: $sdkInclude"

# Only the installed SDK include dir and this script's own directory are on the include path:
# dp100_json.h is self-contained, so no SDK source tree and no third_party headers are used.
$batPath = Join-Path $outDir "build_step.cmd"
$batContent = @"
@echo off
chcp 65001 >nul
call "$vcvars" >nul || exit /b 1
cl /nologo /utf-8 /std:c++20 /EHsc $crtFlag $optFlag /I"$sdkInclude" /I"$scriptDir" /c "$scriptDir\dp100_bridge_c.cpp" /Fo"$outDir\dp100_bridge_c.obj" || exit /b 1
rem The CLR TU uses std::string_view for the allocation-free diagnostics, so it needs C++17
rem (/clr does not support C++20).
cl /nologo /utf-8 /clr /EHa /std:c++17 $crtFlag $optFlag /I"$sdkInclude" /I"$scriptDir" /c "$scriptDir\dp100_bridge_clr.cpp" /Fo"$outDir\dp100_bridge_clr.obj" || exit /b 1
link /nologo /DLL /OUT:"$outDir\ir_dp100_bridge.dll" /IMPLIB:"$outDir\ir_dp100_bridge.lib" "$outDir\dp100_bridge_c.obj" "$outDir\dp100_bridge_clr.obj" || exit /b 1
cl /nologo /utf-8 /std:c++20 /EHsc $crtFlag $optFlag /I"$sdkInclude" /I"$scriptDir" "$scriptDir\dp100_native_probe.cpp" /Fe"$outDir\dp100_native_probe.exe" /Fo"$outDir\dp100_native_probe.obj" || exit /b 1
"@
[System.IO.File]::WriteAllText($batPath, $batContent, (New-Object System.Text.UTF8Encoding($false)))

cmd.exe /c "`"$batPath`""
if ($LASTEXITCODE -ne 0) {
    throw "DP100 bridge build failed with exit code $LASTEXITCODE"
}

Write-Host "Built:"
Write-Host "  $outDir\ir_dp100_bridge.dll"
Write-Host "  $outDir\dp100_native_probe.exe"
