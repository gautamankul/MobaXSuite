; Inno Setup script - builds installer\MobaXSuite-Setup.exe
; Requires: dist\MobaXSuite-gui\ (PyInstaller --onedir output, see build_installer.bat)

#define AppName "MobaXSuite"
#define AppVersion "0.2.0"
#define AppExe "MobaXSuite-gui.exe"

[Setup]
AppId={{B3F1C2A4-6D7E-4A58-9C1B-2E5F7A9D0C31}
AppName={#AppName}
AppVersion={#AppVersion}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
OutputDir=installer
OutputBaseFilename=MobaXSuite-Setup
SetupIconFile=icons\MobaXSuite.ico
UninstallDisplayIcon={app}\{#AppExe}
Compression=lzma2
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; Installs per-machine if run as admin, otherwise per-user (no UAC prompt needed)
PrivilegesRequiredOverridesAllowed=dialog
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional shortcuts:"

[Files]
Source: "dist\MobaXSuite-gui\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "Launch {#AppName}"; Flags: nowait postinstall skipifsilent
