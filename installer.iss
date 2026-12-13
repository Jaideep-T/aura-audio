; ==========================================================================
;  AURA AUDIO - Inno Setup 6 script
;  Packages dist\AuraAudio (built by build.bat) into Output\AuraAudio_Setup.exe
;
;  Up to version 2 the program was called AuraPlay.  Three things keep that name, and
;  nobody sees them: the AppId below (Setup updates an old version instead of installing
;  next to it), the ProgId (Windows remembers it for files that the user opens with this
;  program) and the data folder %APPDATA%\AuraPlay (library and playlists).
; ==========================================================================

#define AppName      "AURA AUDIO"
#define AppVersion   "3.0.0"
#define AppPublisher "AURA AUDIO"
#define AppExeName   "AuraAudio.exe"
#define AppKey       "AuraAudio"
#define AppProgId    "AuraPlay.AudioFile"
#define OldName      "AuraPlay"

[Setup]
AppId={{6B7C2E4A-3F1D-4C8E-9A52-1F0A7B3C9D21}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
VersionInfoVersion={#AppVersion}
VersionInfoDescription={#AppName} Setup
VersionInfoProductName={#AppName}
DefaultDirName={autopf}\{#AppKey}
DefaultGroupName={#AppName}
UsePreviousGroup=no
DisableProgramGroupPage=yes
OutputDir=Output
OutputBaseFilename=AuraAudio_Setup
; app.ico and app_logo.png come from icon_generator.py (build.bat runs it).  The logo is
; the emblem in the top right corner of the wizard pages; Setup scales it to the DPI.
SetupIconFile=app.ico
WizardSmallImageFile=app_logo.png
UninstallDisplayIcon={app}\{#AppExeName}
UninstallDisplayName={#AppName}
; Quick to unpack rather than as small as possible.
Compression=lzma2/fast
SolidCompression=no
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ChangesAssociations=yes
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "assoc"; Description: "Associate audio files (.mp3, .flac, .wav, .ogg, .m4a) with {#AppName}"; GroupDescription: "File associations:"

[InstallDelete]
; program files of an older version that the new one no longer ships
Type: filesandordirs; Name: "{app}\_internal"
; program and shortcuts under the old name
Type: files; Name: "{app}\{#OldName}.exe"
Type: files; Name: "{autodesktop}\{#OldName}.lnk"
Type: files; Name: "{autoprograms}\{#OldName}\{#OldName}.lnk"
Type: files; Name: "{autoprograms}\{#OldName}\Uninstall {#OldName}.lnk"
Type: dirifempty; Name: "{autoprograms}\{#OldName}"

[Files]
Source: "dist\AuraAudio\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Registry]
; --- entries of version 2 and older
Root: HKA; Subkey: "Software\Classes\Applications\{#OldName}.exe"; ValueType: none; Flags: deletekey
Root: HKA; Subkey: "Software\{#OldName}"; ValueType: none; Flags: deletekey
Root: HKA; Subkey: "Software\RegisteredApplications"; ValueType: none; ValueName: "{#OldName}"; Flags: deletevalue

; --- ProgID used by all associated extensions
Root: HKA; Subkey: "Software\Classes\{#AppProgId}"; ValueType: string; ValueName: ""; ValueData: "Audio file ({#AppName})"; Flags: uninsdeletekey; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\{#AppProgId}\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\{#AppExeName},0"; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\{#AppProgId}\shell\open"; ValueType: string; ValueName: "FriendlyAppName"; ValueData: "{#AppName}"; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\{#AppProgId}\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#AppExeName}"" ""%1"""; Tasks: assoc

; --- "Open with" registration for the application itself
Root: HKA; Subkey: "Software\Classes\Applications\{#AppExeName}"; ValueType: string; ValueName: "FriendlyAppName"; ValueData: "{#AppName}"; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\Applications\{#AppExeName}\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#AppExeName}"" ""%1"""
Root: HKA; Subkey: "Software\Classes\Applications\{#AppExeName}\SupportedTypes"; ValueType: string; ValueName: ".mp3"; ValueData: ""
Root: HKA; Subkey: "Software\Classes\Applications\{#AppExeName}\SupportedTypes"; ValueType: string; ValueName: ".flac"; ValueData: ""
Root: HKA; Subkey: "Software\Classes\Applications\{#AppExeName}\SupportedTypes"; ValueType: string; ValueName: ".wav"; ValueData: ""
Root: HKA; Subkey: "Software\Classes\Applications\{#AppExeName}\SupportedTypes"; ValueType: string; ValueName: ".ogg"; ValueData: ""
Root: HKA; Subkey: "Software\Classes\Applications\{#AppExeName}\SupportedTypes"; ValueType: string; ValueName: ".m4a"; ValueData: ""

; --- list the program under Settings > Apps > Default apps
Root: HKA; Subkey: "Software\{#AppKey}"; Flags: uninsdeletekey; Tasks: assoc
Root: HKA; Subkey: "Software\{#AppKey}\Capabilities"; ValueType: string; ValueName: "ApplicationName"; ValueData: "{#AppName}"; Tasks: assoc
Root: HKA; Subkey: "Software\{#AppKey}\Capabilities"; ValueType: string; ValueName: "ApplicationDescription"; ValueData: "Desktop music player"; Tasks: assoc
Root: HKA; Subkey: "Software\{#AppKey}\Capabilities\FileAssociations"; ValueType: string; ValueName: ".mp3"; ValueData: "{#AppProgId}"; Tasks: assoc
Root: HKA; Subkey: "Software\{#AppKey}\Capabilities\FileAssociations"; ValueType: string; ValueName: ".flac"; ValueData: "{#AppProgId}"; Tasks: assoc
Root: HKA; Subkey: "Software\{#AppKey}\Capabilities\FileAssociations"; ValueType: string; ValueName: ".wav"; ValueData: "{#AppProgId}"; Tasks: assoc
Root: HKA; Subkey: "Software\{#AppKey}\Capabilities\FileAssociations"; ValueType: string; ValueName: ".ogg"; ValueData: "{#AppProgId}"; Tasks: assoc
Root: HKA; Subkey: "Software\{#AppKey}\Capabilities\FileAssociations"; ValueType: string; ValueName: ".m4a"; ValueData: "{#AppProgId}"; Tasks: assoc
Root: HKA; Subkey: "Software\RegisteredApplications"; ValueType: string; ValueName: "{#AppName}"; ValueData: "Software\{#AppKey}\Capabilities"; Flags: uninsdeletevalue; Tasks: assoc

; --- per-extension associations.  The default handler is only set for a per-user
;     install: in an all-users install it would replace (and on uninstall delete)
;     the handler every other account on the PC relies on.
Root: HKA; Subkey: "Software\Classes\.mp3\OpenWithProgids"; ValueType: string; ValueName: "{#AppProgId}"; ValueData: ""; Flags: uninsdeletevalue; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\.flac\OpenWithProgids"; ValueType: string; ValueName: "{#AppProgId}"; ValueData: ""; Flags: uninsdeletevalue; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\.wav\OpenWithProgids"; ValueType: string; ValueName: "{#AppProgId}"; ValueData: ""; Flags: uninsdeletevalue; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\.ogg\OpenWithProgids"; ValueType: string; ValueName: "{#AppProgId}"; ValueData: ""; Flags: uninsdeletevalue; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\.m4a\OpenWithProgids"; ValueType: string; ValueName: "{#AppProgId}"; ValueData: ""; Flags: uninsdeletevalue; Tasks: assoc
Root: HKA; Subkey: "Software\Classes\.mp3"; ValueType: string; ValueName: ""; ValueData: "{#AppProgId}"; Flags: uninsdeletevalue; Tasks: assoc; Check: not IsAdminInstallMode
Root: HKA; Subkey: "Software\Classes\.flac"; ValueType: string; ValueName: ""; ValueData: "{#AppProgId}"; Flags: uninsdeletevalue; Tasks: assoc; Check: not IsAdminInstallMode
Root: HKA; Subkey: "Software\Classes\.wav"; ValueType: string; ValueName: ""; ValueData: "{#AppProgId}"; Flags: uninsdeletevalue; Tasks: assoc; Check: not IsAdminInstallMode
Root: HKA; Subkey: "Software\Classes\.ogg"; ValueType: string; ValueName: ""; ValueData: "{#AppProgId}"; Flags: uninsdeletevalue; Tasks: assoc; Check: not IsAdminInstallMode
Root: HKA; Subkey: "Software\Classes\.m4a"; ValueType: string; ValueName: ""; ValueData: "{#AppProgId}"; Flags: uninsdeletevalue; Tasks: assoc; Check: not IsAdminInstallMode

[Run]
Filename: "{app}\{#AppExeName}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{cmd}"; Parameters: "/C taskkill /IM {#AppExeName} /F"; Flags: runhidden; RunOnceId: "KillAuraAudio"

; Only what Setup created.  Never delete {app} as a whole: it may be a folder the
; user picked that also holds other files.
[UninstallDelete]
Type: filesandordirs; Name: "{app}\_internal"
Type: dirifempty; Name: "{app}"

[Code]
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    { the diagnostic log only helps while the program is there }
    DelTree(ExpandConstant('{localappdata}\{#AppKey}\logs'), True, True, True);
    RemoveDir(ExpandConstant('{localappdata}\{#AppKey}'));
    DataDir := ExpandConstant('{userappdata}\AuraPlay');
    if DirExists(DataDir) then
      { silent uninstalls keep the data instead of waiting for an answer }
      if SuppressibleMsgBox('Also remove your {#AppName} library database, playlists and settings?' + #13#10 + DataDir,
                            mbConfirmation, MB_YESNO or MB_DEFBUTTON2, IDNO) = IDYES then
        DelTree(DataDir, True, True, True);
  end;
end;
