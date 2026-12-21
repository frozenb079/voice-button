@echo off
rem Builds dist\VoiceButton\VoiceButton.exe and the installer dist\VoiceButton-Setup-*.exe (needs Inno Setup 6)
cd /d "%~dp0"
if not exist .venv py -m venv .venv || exit /b 1
.venv\Scripts\python -m pip install -q -r requirements.txt || exit /b 1
set NV=.venv\Lib\site-packages\nvidia
.venv\Scripts\pyinstaller --noconfirm --onedir --noconsole --name VoiceButton --icon icon.ico ^
  --add-data "icon.ico;." --collect-data faster_whisper --collect-data customtkinter --collect-binaries ctranslate2 ^
  --add-binary "%NV%\cublas\bin\*.dll;nvidia\cublas\bin" ^
  --add-binary "%NV%\cudnn\bin\*.dll;nvidia\cudnn\bin" ^
  --add-binary "%NV%\cuda_nvrtc\bin\*.dll;nvidia\cuda_nvrtc\bin" ^
  voice_button.pyw || exit /b 1
set ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe
if not exist "%ISCC%" set ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe
if not exist "%ISCC%" (echo Inno Setup 6 not found: winget install JRSoftware.InnoSetup & exit /b 1)
"%ISCC%" /Q installer\VoiceButton.iss || exit /b 1
echo Done: dist\VoiceButton\VoiceButton.exe and dist\VoiceButton-Setup-*.exe
