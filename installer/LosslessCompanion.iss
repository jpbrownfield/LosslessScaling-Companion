#ifndef MyAppVersion
  #define MyAppVersion "0.0.0"
#endif

[Setup]
AppId={{C12E54C7-4244-4C74-A277-109A802AEC12}
AppName=LS Companion
AppVersion={#MyAppVersion}
AppPublisher=LS Companion
DefaultDirName={autopf}\LS Companion
DefaultGroupName=LS Companion
DisableDirPage=no
DisableProgramGroupPage=yes
OutputDir=..\dist\installer
OutputBaseFilename=LosslessCompanion-Setup-x64
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\LosslessCompanion.exe
#ifdef SignRelease
SignTool=companion
SignedUninstaller=yes
#endif

[Files]
Source: "..\dist\LosslessCompanion\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\build\package\MicrosoftEdgeWebview2Setup.exe"; Flags: dontcopy

[Tasks]
Name: "startmenuicon"; Description: "Create a Start Menu shortcut"; GroupDescription: "Shortcuts:"
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"; Flags: unchecked

[Icons]
Name: "{autoprograms}\LS Companion"; Filename: "{app}\LosslessCompanion.exe"; WorkingDir: "{app}"; Comment: "Manage Lossless Scaling profiles"; Tasks: startmenuicon
Name: "{autodesktop}\LS Companion"; Filename: "{app}\LosslessCompanion.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\LosslessCompanion.exe"; Description: "Launch LS Companion as administrator"; Flags: nowait postinstall skipifsilent runascurrentuser
Filename: "{app}\LosslessCompanion.exe"; Parameters: "{code:UpdateLaunchParameters}"; Flags: nowait runascurrentuser; Check: IsAutomaticUpdate

[Code]
const
  SHCNE_UPDATEDIR = $00001000;
  SHCNF_PATHW = $0005;

var
  AutomaticUpdateSucceeded: Boolean;

procedure SHChangeNotify(EventId: Integer; Flags: Cardinal; Path: String; Unused: Integer);
  external 'SHChangeNotify@shell32.dll stdcall';

function OpenProcess(Access: LongWord; InheritHandle: Boolean; ProcessId: LongWord): THandle;
  external 'OpenProcess@kernel32.dll stdcall';
function WaitForSingleObject(Handle: THandle; Milliseconds: LongWord): LongWord;
  external 'WaitForSingleObject@kernel32.dll stdcall';
function CloseHandle(Handle: THandle): Boolean;
  external 'CloseHandle@kernel32.dll stdcall';

function IsAutomaticUpdate: Boolean;
begin
  Result := ExpandConstant('{param:AUTOMATICUPDATE|0}') = '1';
end;

function UpdateLaunchParameters(Param: String): String;
begin
  Result := '';
  if ExpandConstant('{param:REOPENDASHBOARD|0}') = '1' then
    Result := '--reopen-dashboard';
end;

function WebView2Installed: Boolean;
var
  Version: String;
  Key: String;
begin
  Key := 'Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';
  Result := (RegQueryStringValue(HKLM32, Key, 'pv', Version) and
    (Version <> '') and (Version <> '0.0.0.0')) or
    (RegQueryStringValue(HKCU, Key, 'pv', Version) and
    (Version <> '') and (Version <> '0.0.0.0'));
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  Result := '';
  if WebView2Installed then exit;
  ExtractTemporaryFile('MicrosoftEdgeWebview2Setup.exe');
  if not Exec(ExpandConstant('{tmp}\MicrosoftEdgeWebview2Setup.exe'), '/silent /install',
    '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then begin
    Result := 'Could not start the Microsoft Edge WebView2 Runtime installer.';
    exit;
  end;
  if not WebView2Installed then
    Result := 'The dashboard requires Microsoft Edge WebView2 Runtime. Connect to the internet and retry, or install the Runtime from Microsoft before continuing.';
end;

procedure CheckStartMenuShortcut;
var
  Shortcut: String;
begin
  if not WizardIsTaskSelected('startmenuicon') then exit;
  Shortcut := ExpandConstant('{autoprograms}\LS Companion.lnk');
  if FileExists(Shortcut) then begin
    Log('Start Menu shortcut verified: ' + Shortcut);
    SHChangeNotify(SHCNE_UPDATEDIR, SHCNF_PATHW, ExtractFileDir(Shortcut), 0);
  end else begin
    Log('Selected Start Menu shortcut is missing: ' + Shortcut);
    if not WizardSilent then
      MsgBox('Setup could not create the Start Menu shortcut. You can open LS Companion from ' +
        ExpandConstant('{app}\LosslessCompanion.exe') + '.', mbInformation, MB_OK);
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then CheckStartMenuShortcut;
  if CurStep = ssDone then AutomaticUpdateSucceeded := True;
end;

procedure DeinitializeSetup;
var
  PreviousApplication: String;
  ResultCode: Integer;
begin
  if not IsAutomaticUpdate or AutomaticUpdateSucceeded then exit;
  PreviousApplication := ExpandConstant('{param:DIR|}') + '\LosslessCompanion.exe';
  if FileExists(PreviousApplication) then
    Exec(PreviousApplication, UpdateLaunchParameters(''), ExtractFileDir(PreviousApplication), SW_SHOWNORMAL, ewNoWait, ResultCode);
end;

function WaitForCompanion: Boolean;
var
  ProcessId: Integer;
  ProcessHandle: THandle;
begin
  Result := True;
  { Shared by update and the confirmed in-app uninstall. }
  ProcessId := StrToIntDef(ExpandConstant('{param:WAITPID|0}'), 0);
  if ProcessId <= 0 then begin Result := False; exit; end;
  ProcessHandle := OpenProcess($00100000, False, ProcessId);
  if ProcessHandle = 0 then begin
    { ERROR_INVALID_PARAMETER means Companion has already exited. }
    Result := DLLGetLastError = 87;
    exit;
  end;
  try
    Result := WaitForSingleObject(ProcessHandle, 60000) = 0;
    if not Result then Log('Companion did not exit; operation aborted.');
  finally
    CloseHandle(ProcessHandle);
  end;
end;

function InitializeSetup: Boolean;
begin
  Result := True;
  if IsAutomaticUpdate then Result := WaitForCompanion;
end;

function InitializeUninstall: Boolean;
var
  DataDir, Request: String;
  Owner: AnsiString;
  Attempt: Integer;
begin
  Result := True;
  if ExpandConstant('{param:PURGECOMPANION|0}') <> '1' then exit;
  Result := False;
  DataDir := ExpandConstant('{localappdata}\LSCompanion');
  Request := DataDir + '\.uninstall-request';
  if not LoadStringFromFile(Request, Owner) then exit;
  if String(Owner) <> ExpandConstant('{param:WAITPID|0}') then exit;
  if not WaitForCompanion then exit;
  { WebView2 and the runtime logger may be releasing file handles. }
  for Attempt := 1 to 10 do begin
    if not DirExists(DataDir) or DelTree(DataDir, True, True, True) then begin
      Result := True;
      exit;
    end;
    Sleep(500);
  end;
  MsgBox('Close any programs using ' + DataDir + ' and retry uninstalling LS Companion.', mbError, MB_OK);
end;
