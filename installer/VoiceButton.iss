; Установщик VoiceButton. Собирается из build.bat после PyInstaller (нужен Inno Setup 6).
; Ставит программу в профиль пользователя: права администратора не нужны.
#define AppName "VoiceButton"
#define AppVersion "3.2.0"
#define AppExe "VoiceButton.exe"

[Setup]
AppId={{CCE5E6FA-86A1-4854-82C6-CB3F6A235726}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=frozenb079
AppPublisherURL=https://github.com/frozenb079/voice-button
AppSupportURL=https://github.com/frozenb079/voice-button/issues
DefaultDirName={autopf}\{#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
; Программа одна на систему: перед установкой и удалением её нужно закрыть
AppMutex=VoiceButton.SingleInstance
CloseApplications=yes
OutputDir=..\dist
OutputBaseFilename=VoiceButton-Setup-{#AppVersion}
SetupIconFile=..\icon.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
LZMANumBlockThreads=8

[Languages]
Name: "ru"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
ru.AutoStart=Запускать вместе с Windows
en.AutoStart=Start with Windows
ru.DeleteModels=Удалить скачанные модели распознавания и настройки VoiceButton?%n%nМодели занимают от 0,5 до 5 ГБ. Если оставить, при повторной установке их не придётся скачивать.
en.DeleteModels=Delete downloaded speech models and VoiceButton settings?%n%nModels take 0.5 to 5 GB. Keep them to skip the download if you reinstall.

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "autostart"; Description: "{cm:AutoStart}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[InstallDelete]
; файлы прошлой версии, которых в новой может не быть
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\dist\VoiceButton\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon
Name: "{userstartup}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: autostart

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}"

[Code]
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Hub: String;
begin
  if (CurUninstallStep = usPostUninstall) and not UninstallSilent and
     (MsgBox(CustomMessage('DeleteModels'), mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES) then
  begin
    { shortcut: кэш ищем только в стандартном месте; если задан HF_HOME, модели останутся }
    Hub := ExpandConstant('{%USERPROFILE}\.cache\huggingface\hub\');
    DelTree(Hub + 'models--mobiuslabsgmbh--faster-whisper-large-v3-turbo', True, True, True);
    DelTree(Hub + 'models--Systran--faster-whisper-large-v3', True, True, True);
    DelTree(Hub + 'models--Systran--faster-whisper-medium', True, True, True);
    DelTree(Hub + 'models--Systran--faster-whisper-small', True, True, True);
    DelTree(ExpandConstant('{localappdata}\VoiceButton'), True, True, True);
  end;
end;
