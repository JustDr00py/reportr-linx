# Builds dist\windows\reportr (PyInstaller one-folder), adds WinSW, and runs Inno Setup when
# it is installed. Run from the repository root in PowerShell:
#   powershell -ExecutionPolicy Bypass -File deploy\windows\build.ps1
param(
    # Python to build with, e.g. "py -3.13" or "C:\Python312\python.exe". Default: the first
    # of Python 3.13, 3.12, 3.11 found through the py launcher, then python on PATH.
    [string]$Python = "",
    [string]$WinSWVersion = "2.12.0",
    [switch]$SkipInstaller
)
$ErrorActionPreference = "Stop"
$root = (Resolve-Path "$PSScriptRoot\..\..").Path
# Each build gets a fresh folder: PyInstaller would otherwise have to delete the previous
# build, which fails whenever Explorer, antivirus, OneDrive or the indexer holds a file in it.
$builds = Join-Path $root "dist\windows"
$out = Join-Path $builds (Get-Date -Format "yyyyMMdd-HHmmss")
Set-Location $root

# PowerShell does not stop when an external program fails: check each exit code.
function Invoke-Checked([string]$What, [scriptblock]$Command) {
    & $Command
    if ($LASTEXITCODE -ne 0) { throw "$What failed (exit code $LASTEXITCODE)." }
}

function Test-Python([string]$Exe, [string[]]$PyArgs) {
    try {
        $v = & $Exe @PyArgs -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        return ($LASTEXITCODE -eq 0) -and ($v -in @("3.11", "3.12", "3.13"))
    } catch { return $false }
}

$pyExe = $null; $pyArgs = @()
if ($Python) {
    if (Test-Path $Python -PathType Leaf) {
        $pyExe = $Python
    } else {
        $parts = $Python -split " ", 2
        $pyExe = $parts[0]; if ($parts.Count -gt 1) { $pyArgs = @($parts[1]) }
    }
    if (-not (Test-Python $pyExe $pyArgs)) { throw "'$Python' is not Python 3.11, 3.12 or 3.13." }
} else {
    foreach ($ver in @("3.13", "3.12", "3.11")) {
        if (Test-Python "py" @("-$ver")) { $pyExe = "py"; $pyArgs = @("-$ver"); break }
    }
    if (-not $pyExe -and (Test-Python "python" @())) { $pyExe = "python" }
    if (-not $pyExe) {
        throw "Python 3.11, 3.12 or 3.13 was not found. Install it from https://www.python.org/downloads/windows/ (tick 'Add python.exe to PATH'), open a new PowerShell window and run this script again, or pass -Python with the path to python.exe."
    }
}
Write-Host "Building with: $pyExe $pyArgs"

if (Test-Path .venv-build -PathType Container) {
    if (-not (Test-Path .venv-build\Scripts\python.exe)) { Remove-Item .venv-build -Recurse -Force }
}
Invoke-Checked "Creating the build environment" { & $pyExe @pyArgs -m venv .venv-build }
$venvPy = Join-Path $root ".venv-build\Scripts\python.exe"
Invoke-Checked "Upgrading pip" { & $venvPy -m pip install --upgrade pip }
Invoke-Checked "Installing reportr and build tools" { & $venvPy -m pip install ".[build]" }
# Tidy up earlier builds; any that are still locked are left for next time.
if (Test-Path $builds) {
    Get-ChildItem $builds -Force | ForEach-Object { Remove-Item $_.FullName -Recurse -Force -ErrorAction SilentlyContinue }
}
New-Item -ItemType Directory -Force -Path $out | Out-Null
Invoke-Checked "PyInstaller" { & $venvPy -m PyInstaller --noconfirm --distpath "$out" --workpath build\pyinstaller deploy\windows\reportr.spec }

# Smoke test: the frozen executable must start far enough to print its help.
& "$out\reportr\reportr.exe" --help | Out-Null
if ($LASTEXITCODE -ne 0) { throw "reportr.exe --help failed" }

$winswCache = Join-Path $root "build\WinSW-$WinSWVersion-x64.exe"
if (-not (Test-Path $winswCache)) {
    New-Item -ItemType Directory -Force -Path (Split-Path $winswCache) | Out-Null
    $ProgressPreference = "SilentlyContinue"
    Invoke-WebRequest "https://github.com/winsw/winsw/releases/download/v$WinSWVersion/WinSW-x64.exe" -OutFile $winswCache -UseBasicParsing
}
Copy-Item $winswCache (Join-Path $out "reportr-service.exe") -Force
Copy-Item deploy\windows\reportr-service.xml $out -Force
Copy-Item deploy\windows\reportr.example.toml $out -Force
Copy-Item deploy\windows\install-database.ps1 $out -Force

$iscc = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe"
if (-not $SkipInstaller -and (Test-Path $iscc)) {
    Invoke-Checked "Inno Setup" { & $iscc "/DSourceDir=$out" deploy\windows\installer.iss }
    Write-Host "Installer: dist\reportr-setup.exe"
} else {
    Write-Host "Built $out (Inno Setup 6 not found or skipped: no installer)."
}
