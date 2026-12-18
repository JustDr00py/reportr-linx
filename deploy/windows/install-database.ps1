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
    Invoke-WebRequest "https://get.enterprisedb.com/postgresql/postgresql-$PgVersion-windows-x64.exe" -OutFile $pgInstaller
    & $pgInstaller --mode unattended --unattendedmodeui none --superpassword $SuperPassword `
        --serverport $Port --servicename postgresql-x64-16 --enable-components server,commandlinetools | Out-Null
    # Keep the superuser password for the administrator; nothing else uses it.
    New-Item -ItemType Directory -Force -Path (Split-Path $secretFile) | Out-Null
    Set-Content -Path $secretFile -Value $SuperPassword
    icacls $secretFile /inheritance:r /grant:r "Administrators:F" "SYSTEM:F" | Out-Null
}
if ($Install) {
    $tsZip = Join-Path $temp "timescaledb.zip"
    Invoke-WebRequest "https://github.com/timescale/timescaledb/releases/download/$TimescaleVersion/timescaledb-postgresql-16-windows-amd64.zip" -OutFile $tsZip
    Expand-Archive $tsZip -DestinationPath "$temp\ts" -Force
    $setup = Get-ChildItem "$temp\ts" -Recurse -Filter "setup.exe" | Select-Object -First 1
    & $setup.FullName --yes --pgconfig "$pgRoot\bin\pg_config.exe" --conf-path "$pgRoot\data\postgresql.conf"
    Restart-Service postgresql-x64-16
}

$env:PGPASSWORD = $SuperPassword
$password = New-Secret
$psql = "$pgRoot\bin\psql.exe"
& $psql -U postgres -p $Port -h localhost -v ON_ERROR_STOP=1 -c "DO `$`$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'reportr') THEN CREATE ROLE reportr LOGIN; END IF; END `$`$;"
& $psql -U postgres -p $Port -h localhost -v ON_ERROR_STOP=1 -c "ALTER ROLE reportr PASSWORD '$password';"
Assert-Ok "Creating the reportr database user"
$exists = & $psql -U postgres -p $Port -h localhost -tAc "SELECT 1 FROM pg_database WHERE datname = 'reportr'"
if (-not $exists) { & $psql -U postgres -p $Port -h localhost -v ON_ERROR_STOP=1 -c "CREATE DATABASE reportr OWNER reportr;"; Assert-Ok "Creating the reportr database" }
# The extension needs a superuser; reportr itself runs without superuser rights.
& $psql -U postgres -p $Port -h localhost -d reportr -c "CREATE EXTENSION IF NOT EXISTS timescaledb;"
Remove-Item Env:\PGPASSWORD

$url = "postgresql://reportr:$password@localhost:$Port/reportr"
$text = Get-Content $ConfigPath -Raw
$text = $text -replace 'url = ".*"', "url = `"$url`""
Set-Content -Path $ConfigPath -Value $text -Encoding UTF8
Write-Host "Database ready; reportr.toml updated."
