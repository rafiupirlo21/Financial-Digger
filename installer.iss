#define AppVersion GetEnv('FD_VERSION')
[Setup]
AppId=FinancialDigger.LocalDesktop
AppName=Financial Digger
AppVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\FinancialDigger
DefaultGroupName=Financial Digger
PrivilegesRequired=lowest
OutputDir=output
OutputBaseFilename=FinancialDigger-Setup
Compression=lzma2
SolidCompression=yes
CloseApplications=yes
[Files]
Source: "dist\FinancialDigger.exe"; DestDir: "{app}"; Flags: ignoreversion
[Icons]
Name: "{group}\Financial Digger"; Filename: "{app}\FinancialDigger.exe"
Name: "{userdesktop}\Financial Digger"; Filename: "{app}\FinancialDigger.exe"
[Run]
Filename: "{app}\FinancialDigger.exe"; Description: "Launch Financial Digger"; Flags: nowait postinstall skipifsilent
