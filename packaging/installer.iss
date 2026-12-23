; One setup file for Automation.exe (Inno Setup 6). Compiled by:
;   python packaging/build_desktop.py --installer dist/sending-schedule/Automation
;
; Installs for the current Windows user, without administrator rights: the app writes its config next to the exe.
; Only the files listed under [Files] are ever packed, so a workspace choice, consent record, list, log or Admin.exe
; in or beside the source folder cannot end up in the installer.

#if !Defined(App) || !Defined(Settings) || !Defined(Version)
  #error Build this through packaging/build_desktop.py --installer
#endif

[Setup]
AppId={{6F3C2E1A-8B4D-4C7E-9A51-2D7E0B9F4C11}
AppName=Mail Automation
AppVersion={#Version}
AppPublisher=Mail Automation
DefaultDirName={localappdata}\Programs\Mail Automation
PrivilegesRequired=lowest
DisableProgramGroupPage=yes
OutputBaseFilename=MailAutomation-Setup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
; Never close a running automation from here; see AppIsRunning below.
CloseApplications=no
UninstallDisplayIcon={app}\Automation.exe

[InstallDelete]
; Program files of the previous version. config, .cache and results are not touched.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "{#App}\Automation.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#App}\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#App}\drivers\geckodriver.exe"; DestDir: "{app}\drivers"; Flags: ignoreversion
Source: "{#Settings}"; DestDir: "{app}\config"; DestName: "settings.json"; Flags: ignoreversion
; Users edit their schedule in the app: an update or uninstall keeps it.
Source: "{#App}\config\schedules.yaml"; DestDir: "{app}\config"; Flags: onlyifdoesntexist uninsneveruninstall

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"

[Icons]
Name: "{autoprograms}\Mail Automation"; Filename: "{app}\Automation.exe"
Name: "{autodesktop}\Mail Automation"; Filename: "{app}\Automation.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Automation.exe"; Description: "Start Mail Automation"; Flags: nowait postinstall skipifsilent

[Code]
const
  RunningText = 'Mail Automation is open. Let the current run finish, close the app and try again.';

{ Windows refuses write access to an exe that is running. }
function AppIsRunning: Boolean;
var
  F: TFileStream;
begin
  Result := False;
  if FileExists(ExpandConstant('{app}\Automation.exe')) then
  try
    F := TFileStream.Create(ExpandConstant('{app}\Automation.exe'), fmOpenReadWrite);
    F.Free;
  except
    Result := True;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  if AppIsRunning then
    Result := RunningText;
end;

function InitializeUninstall: Boolean;
begin
  Result := not AppIsRunning;
  if not Result then
    SuppressibleMsgBox(RunningText, mbError, MB_OK, IDOK);
end;

function HasFirefox: Boolean;
begin
  Result := RegKeyExists(HKLM64, 'SOFTWARE\Mozilla\Mozilla Firefox') or
            RegKeyExists(HKLM32, 'SOFTWARE\Mozilla\Mozilla Firefox') or
            RegKeyExists(HKCU, 'SOFTWARE\Mozilla\Mozilla Firefox');
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if (CurStep = ssPostInstall) and not HasFirefox then
    SuppressibleMsgBox('Mail Automation also needs Mozilla Firefox, which was not found on this computer. ' +
                       'Install it from www.mozilla.org before the first run.', mbInformation, MB_OK, IDOK);
end;
