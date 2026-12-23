# Installs PostgreSQL 16 + TimescaleDB on this PC (when -Install), creates the reportr role and
# database, and writes the DSN into reportr.toml. Called by the installer; can be re-run.
# Needs administrator rights. Downloads come from the official EDB and Timescale releases.
param(
    [Parameter(Mandatory)] [string]$ConfigPath,
    [switch]$Install,
    [string]$PgVersion = "16.6-1",
    [string]$TimescaleVersion = "2.17.2",
    [string]$Port = "5432",
    [string]$SuperPassword = ""
)
$ErrorActionPreference = "Stop"
# The installer runs this hidden: keep a log, and never wait for input.
$logDir = "C:\ProgramData\reportr"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
Start-Transcript -Path (Join-Path $logDir "install-database.log") -Append | Out-Null
# Windows PowerShell 5.1 downloads very slowly while it draws a progress bar.
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
function Step($Text) { Write-Host "$(Get-Date -Format 'HH:mm:ss')  $Text" }
function New-Secret { -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 24 | ForEach-Object { [char]$_ }) }
$pgRoot = "C:\Program Files\PostgreSQL\16"
$temp = Join-Path $env:TEMP "reportr-db"
New-Item -ItemType Directory -Force -Path $temp | Out-Null
$secretFile = "C:\ProgramData\reportr\postgres-superuser.txt"
# On a re-run, reuse the password of the PostgreSQL this script installed earlier.
if (-not $SuperPassword -and (Test-Path $secretFile)) { $SuperPassword = (Get-Content $secretFile -Raw).Trim() }
if (-not $SuperPassword) { $SuperPassword = New-Secret }
# Native programs do not raise errors in PowerShell: stop before reportr.toml gets a wrong password.
function Assert-Ok($What) { if ($LASTEXITCODE -ne 0) { throw "$What failed (exit code $LASTEXITCODE)" } }

if ($Install -and -not (Test-Path "$pgRoot\bin\psql.exe")) {
    $pgInstaller = Join-Path $temp "postgresql.exe"
    Step "Downloading PostgreSQL $PgVersion"
    Invoke-WebRequest "https://get.enterprisedb.com/postgresql/postgresql-$PgVersion-windows-x64.exe" -OutFile $pgInstaller -UseBasicParsing
    Step "Installing PostgreSQL (a few minutes)"
    $p = Start-Process -FilePath $pgInstaller -Wait -PassThru -ArgumentList @(
        "--mode", "unattended", "--unattendedmodeui", "none", "--superpassword", $SuperPassword,
        "--serverport", $Port, "--servicename", "postgresql-x64-16", "--enable-components", "server,commandlinetools")
    if ($p.ExitCode -ne 0) { throw "The PostgreSQL installer failed (exit code $($p.ExitCode)); see the bitrock_installer log in $env:TEMP" }
    if (-not (Test-Path "$pgRoot\bin\psql.exe")) { throw "PostgreSQL did not install to $pgRoot" }
    # Keep the superuser password for the administrator; nothing else uses it.
    New-Item -ItemType Directory -Force -Path (Split-Path $secretFile) | Out-Null
    Set-Content -Path $secretFile -Value $SuperPassword
    icacls $secretFile /inheritance:r /grant:r "Administrators:F" "SYSTEM:F" | Out-Null
}
if ($Install) {
    $tsZip = Join-Path $temp "timescaledb.zip"
    Step "Downloading TimescaleDB $TimescaleVersion"
    Invoke-WebRequest "https://github.com/timescale/timescaledb/releases/download/$TimescaleVersion/timescaledb-postgresql-16-windows-amd64.zip" -OutFile $tsZip -UseBasicParsing
    if (Test-Path "$temp\ts") { Remove-Item "$temp\ts" -Recurse -Force }
    Expand-Archive $tsZip -DestinationPath "$temp\ts" -Force
    # Copy the files ourselves: Timescale's setup.exe asks questions and would wait forever here.
    Step "Installing TimescaleDB into PostgreSQL"
    $dlls = Get-ChildItem "$temp\ts" -Recurse -Filter "*.dll"
    if (-not $dlls) { throw "The TimescaleDB download has no DLLs" }
    $dlls | Copy-Item -Destination "$pgRoot\lib" -Force
    Get-ChildItem "$temp\ts" -Recurse -Include "*.control", "*.sql" | Copy-Item -Destination "$pgRoot\share\extension" -Force
    $conf = "$pgRoot\data\postgresql.conf"
    $lines = Get-Content $conf | Where-Object { $_ -notmatch '^\s*shared_preload_libraries\s*=' }
    $lines += "shared_preload_libraries = 'timescaledb'"
    Set-Content -Path $conf -Value $lines -Encoding ASCII
    Step "Restarting PostgreSQL"
    Restart-Service postgresql-x64-16
    Start-Sleep -Seconds 3
}

$env:PGPASSWORD = $SuperPassword
$password = New-Secret
$psql = "$pgRoot\bin\psql.exe"
if (-not (Test-Path $psql)) { throw "psql.exe not found in $pgRoot\bin: is PostgreSQL 16 installed?" }
# -w: fail instead of asking for a password nobody can type in a hidden window.
$env:PGCONNECT_TIMEOUT = "15"
Step "Creating the reportr database"
& $psql -w -U postgres -p $Port -h localhost -v ON_ERROR_STOP=1 -c "DO `$`$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'reportr') THEN CREATE ROLE reportr LOGIN; END IF; END `$`$;"
Assert-Ok "Signing in to PostgreSQL as postgres (wrong superuser password? see $secretFile)"
& $psql -w -U postgres -p $Port -h localhost -v ON_ERROR_STOP=1 -c "ALTER ROLE reportr PASSWORD '$password';"
Assert-Ok "Creating the reportr database user"
$exists = & $psql -w -U postgres -p $Port -h localhost -tAc "SELECT 1 FROM pg_database WHERE datname = 'reportr'"
if (-not $exists) { & $psql -w -U postgres -p $Port -h localhost -v ON_ERROR_STOP=1 -c "CREATE DATABASE reportr OWNER reportr;"; Assert-Ok "Creating the reportr database" }
# The extension needs a superuser; reportr itself runs without superuser rights.
& $psql -w -U postgres -p $Port -h localhost -d reportr -c "CREATE EXTENSION IF NOT EXISTS timescaledb;"
if ($LASTEXITCODE -ne 0) { Write-Warning "TimescaleDB is not enabled; reportr still works on plain PostgreSQL." }
Remove-Item Env:\PGPASSWORD

$url = "postgresql://reportr:$password@localhost:$Port/reportr"
$text = Get-Content $ConfigPath -Raw
$text = $text -replace 'url = ".*"', "url = `"$url`""
Set-Content -Path $ConfigPath -Value $text -Encoding UTF8
Step "Database ready; reportr.toml updated."
Stop-Transcript | Out-Null
