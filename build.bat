@echo off
rem Builds dist\VoiceButton\VoiceButton.exe and dist\VoiceButton.zip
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
powershell -NoProfile -Command "Compress-Archive -Force -Path dist\VoiceButton -DestinationPath dist\VoiceButton.zip" || exit /b 1
echo Done: dist\VoiceButton\VoiceButton.exe
