@echo off
rem Builds dist\VoiceButton.exe
cd /d "%~dp0"
if not exist .venv py -m venv .venv || exit /b 1
.venv\Scripts\python -m pip install -q pyinstaller==6.22.3 || exit /b 1
.venv\Scripts\pyinstaller --noconfirm --onefile --noconsole --name VoiceButton --icon icon.ico voice_button.pyw || exit /b 1
echo Done: dist\VoiceButton.exe
