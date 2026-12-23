; Inno Setup script for reportr (built by build.ps1 with /DSourceDir=<dist\windows\yyyyMMdd-HHmmss>).
#define AppVersion "0.1.0"
[Setup]
AppName=reportr
AppVersion={#AppVersion}
DefaultDirName={autopf}\reportr
DefaultGroupName=reportr
OutputDir=..\..\dist
OutputBaseFilename=reportr-setup
PrivilegesRequired=admin
ArchitecturesInstallIn64BitMode=x64compatible
Compression=lzma2
SolidCompression=yes

[Files]
Source: "{#SourceDir}\reportr\*"; DestDir: "{app}\reportr"; Flags: recursesubdirs ignoreversion
Source: "{#SourceDir}\reportr-service.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\reportr-service.xml"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\install-database.ps1"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\reportr.example.toml"; DestDir: "{app}"; DestName: "reportr.toml"; Flags: onlyifdoesntexist uninsneveruninstall

[Dirs]
Name: "{commonappdata}\reportr"; Permissions: system-full admins-full

[Icons]
Name: "{group}\reportr (web UI)"; Filename: "http://localhost:8080/"

[Code]
var
  DbPage: TInputOptionWizardPage;
  ServerPage: TInputQueryWizardPage;
  SitePage: TInputQueryWizardPage;

procedure InitializeWizard;
begin
  DbPage := CreateInputOptionPage(wpSelectDir, 'Database', 'Where should reportr keep its data?',
    'reportr stores samples in PostgreSQL (with TimescaleDB when available).', True, False);
  DbPage.Add('Install PostgreSQL 16 + TimescaleDB on this PC (recommended)');
  DbPage.Add('Use an existing PostgreSQL server');
  DbPage.SelectedValueIndex := 0;
  ServerPage := CreateInputQueryPage(DbPage.ID, 'Existing PostgreSQL server', 'Connection details',
    'The database must exist and the user must own it. Ask your DBA to run CREATE EXTENSION timescaledb in it for best performance.');
  ServerPage.Add('Host:', False); ServerPage.Values[0] := 'localhost';
  ServerPage.Add('Port:', False); ServerPage.Values[1] := '5432';
  ServerPage.Add('Database:', False); ServerPage.Values[2] := 'reportr';
  ServerPage.Add('User:', False); ServerPage.Values[3] := 'reportr';
  ServerPage.Add('Password (no quotes or backslashes):', True);
  SitePage := CreateInputQueryPage(ServerPage.ID, 'Site', 'Time zone',
    'IANA time zone of the building (billing months and report days follow it), e.g. America/Los_Angeles.');
  SitePage.Add('Time zone:', False); SitePage.Values[0] := 'America/Los_Angeles';
end;

{ True when reportr.toml already holds a real database connection: this is an update, so the
  database, time zone and other settings are left alone. }
function IsConfigured: Boolean;
var Text: AnsiString;
begin
  Result := LoadStringFromFile(AddBackslash(WizardDirValue) + 'reportr.toml', Text) and
            (Pos('reportr:PASSWORD@', String(Text)) = 0);
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := False;
  if (PageID = DbPage.ID) or (PageID = ServerPage.ID) or (PageID = SitePage.ID) then
    Result := IsConfigured or ((PageID = ServerPage.ID) and (DbPage.SelectedValueIndex = 0));
end;

{ An update cannot replace files that the running service holds open. }
function PrepareToInstall(var NeedsRestart: Boolean): String;
var Code: Integer;
begin
  Result := '';
  if FileExists(ExpandConstant('{app}\reportr-service.exe')) then begin
    Exec(ExpandConstant('{sys}\net.exe'), 'stop reportr', '', SW_HIDE, ewWaitUntilTerminated, Code);
    Sleep(2000);
  end;
end;

procedure SetToml(Key, Value: String);
var Lines: TArrayOfString; I: Integer; Path: String;
begin
  Path := ExpandConstant('{app}\reportr.toml');
  if LoadStringsFromFile(Path, Lines) then begin
    for I := 0 to GetArrayLength(Lines) - 1 do
      if Pos(Key + ' =', Trim(Lines[I])) = 1 then Lines[I] := Key + ' = "' + Value + '"';
    SaveStringsToUTF8File(Path, Lines, False);
  end;
end;

procedure ConfigureFirstInstall;
var Code: Integer; Args, DataDir: String;
begin
    SetToml('timezone', SitePage.Values[0]);
    DataDir := ExpandConstant('{commonappdata}\reportr');
    StringChangeEx(DataDir, '\', '/', True);  { backslashes are escapes in TOML }
    SetToml('data_dir', DataDir);
    if DbPage.SelectedValueIndex = 0 then begin
      Args := '-ExecutionPolicy Bypass -File "' + ExpandConstant('{app}\install-database.ps1') +
              '" -Install -ConfigPath "' + ExpandConstant('{app}\reportr.toml') + '"';
      WizardForm.StatusLabel.Caption := 'Installing PostgreSQL and TimescaleDB (several minutes)...';
      if not Exec('powershell.exe', Args, '', SW_HIDE, ewWaitUntilTerminated, Code) or (Code <> 0) then
        MsgBox('The database setup did not finish (code ' + IntToStr(Code) + '). Run install-database.ps1 again from ' +
               ExpandConstant('{app}') + ' as administrator, or enter an existing server in reportr.toml.', mbError, MB_OK);
    end else
      { key=value form, so '@', ':' and '/' in the password need no URL encoding }
      SetToml('url', 'host=' + ServerPage.Values[0] + ' port=' + ServerPage.Values[1] +
              ' dbname=' + ServerPage.Values[2] + ' user=' + ServerPage.Values[3] +
              ' password=''' + ServerPage.Values[4] + '''');
end;

procedure CurStepChanged(CurStep: TSetupStep);
var Code: Integer;
begin
  if CurStep = ssPostInstall then begin
    if not IsConfigured then ConfigureFirstInstall;
    Exec(ExpandConstant('{app}\reportr-service.exe'), 'install', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Code);
    Exec(ExpandConstant('{app}\reportr-service.exe'), 'start', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Code);
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var Code: Integer;
begin
  if CurUninstallStep = usUninstall then begin
    Exec(ExpandConstant('{app}\reportr-service.exe'), 'stop', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Code);
    Exec(ExpandConstant('{app}\reportr-service.exe'), 'uninstall', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Code);
  end;
end;

[Run]
Filename: "http://localhost:8080/"; Description: "Open reportr"; Flags: postinstall shellexec nowait skipifsilent
