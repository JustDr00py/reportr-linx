# Builds dist\windows\reportr (PyInstaller one-folder), adds WinSW, and runs Inno Setup when
# it is installed. Run from the repository root in PowerShell:
#   powershell -ExecutionPolicy Bypass -File deploy\windows\build.ps1
param(
    [string]$Python = "py -3.12",
    [string]$WinSWVersion = "2.12.0",
    [switch]$SkipInstaller
)
$ErrorActionPreference = "Stop"
$root = (Resolve-Path "$PSScriptRoot\..\..").Path
$out = Join-Path $root "dist\windows"
Set-Location $root

Invoke-Expression "$Python -m venv .venv-build"
& .venv-build\Scripts\python.exe -m pip install --upgrade pip
& .venv-build\Scripts\python.exe -m pip install ".[build]"
& .venv-build\Scripts\pyinstaller.exe --noconfirm --distpath "$out" --workpath build\pyinstaller deploy\windows\reportr.spec

# Smoke test: the frozen executable must start far enough to print its help.
& "$out\reportr\reportr.exe" --help | Out-Null
if ($LASTEXITCODE -ne 0) { throw "reportr.exe --help failed" }

$winsw = Join-Path $out "reportr-service.exe"
if (-not (Test-Path $winsw)) {
    Invoke-WebRequest "https://github.com/winsw/winsw/releases/download/v$WinSWVersion/WinSW-x64.exe" -OutFile $winsw
}
Copy-Item deploy\windows\reportr-service.xml $out -Force
Copy-Item deploy\windows\reportr.example.toml $out -Force
Copy-Item deploy\windows\install-database.ps1 $out -Force

$iscc = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe"
if (-not $SkipInstaller -and (Test-Path $iscc)) {
    & $iscc "/DSourceDir=$out" deploy\windows\installer.iss
    Write-Host "Installer: dist\reportr-setup.exe"
} else {
    Write-Host "Built $out (Inno Setup 6 not found or skipped: no installer)."
}
