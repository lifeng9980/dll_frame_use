param(
    [string]$Configuration = "Release"
)

$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$useRoot = Resolve-Path (Join-Path $scriptDir "..\..")
$sdkRoot = Resolve-Path (Join-Path $useRoot "..\dll_frame")
$sdkInclude = Join-Path $sdkRoot "include"
$sdkThirdParty = Join-Path $sdkRoot "third_party\nlohmann_json\include"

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

$batPath = Join-Path $outDir "build_step.cmd"
$batContent = @"
@echo off
chcp 65001 >nul
call "$vcvars" >nul || exit /b 1
cl /nologo /utf-8 /std:c++20 /EHsc $crtFlag $optFlag /I"$sdkInclude" /I"$sdkThirdParty" /I"$scriptDir" /c "$scriptDir\dp100_bridge_c.cpp" /Fo"$outDir\dp100_bridge_c.obj" || exit /b 1
cl /nologo /utf-8 /clr /EHa $crtFlag $optFlag /I"$sdkInclude" /I"$scriptDir" /c "$scriptDir\dp100_bridge_clr.cpp" /Fo"$outDir\dp100_bridge_clr.obj" || exit /b 1
link /nologo /DLL /OUT:"$outDir\ir_dp100_bridge.dll" /IMPLIB:"$outDir\ir_dp100_bridge.lib" "$outDir\dp100_bridge_c.obj" "$outDir\dp100_bridge_clr.obj" || exit /b 1
cl /nologo /utf-8 /std:c++20 /EHsc $crtFlag $optFlag /I"$sdkInclude" /I"$sdkThirdParty" /I"$scriptDir" "$scriptDir\dp100_native_probe.cpp" /Fe"$outDir\dp100_native_probe.exe" /Fo"$outDir\dp100_native_probe.obj" || exit /b 1
"@
[System.IO.File]::WriteAllText($batPath, $batContent, (New-Object System.Text.UTF8Encoding($false)))

cmd.exe /c "`"$batPath`""
if ($LASTEXITCODE -ne 0) {
    throw "DP100 bridge build failed with exit code $LASTEXITCODE"
}

Write-Host "Built:"
Write-Host "  $outDir\ir_dp100_bridge.dll"
Write-Host "  $outDir\dp100_native_probe.exe"
