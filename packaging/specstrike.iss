; Inno Setup script for the SpecStrike installer; build.ps1 passes /DAppVersion=... and /DSourceDir=...
; Per-user install: no administrator rights, nothing outside the user's own folders.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef SourceDir
  #define SourceDir "dist\SpecStrike"
#endif

[Setup]
AppId={{6F1C8C55-2B7E-4C4B-9C1E-5A3F3C2E7B11}
AppName=SpecStrike
AppVersion={#AppVersion}
AppVerName=SpecStrike {#AppVersion}
AppPublisher=SpecStrike contributors
DefaultDirName={localappdata}\Programs\SpecStrike
DefaultGroupName=SpecStrike
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=dist
OutputBaseFilename=SpecStrike-{#AppVersion}-setup
SetupIconFile=build\stage\specstrike.ico
UninstallDisplayIcon={app}\SpecStrike.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
LicenseFile=..\LICENSE

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\SpecStrike"; Filename: "{app}\SpecStrike.exe"
Name: "{autodesktop}\SpecStrike"; Filename: "{app}\SpecStrike.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\SpecStrike.exe"; Description: "{cm:LaunchProgram,SpecStrike}"; Flags: nowait postinstall skipifsilent

; Projects, settings (~\.specstrike), the API key (Credential Manager) and downloaded tools
; (%LOCALAPPDATA%\SpecStrike\tools) are the user's and stay after uninstall.
