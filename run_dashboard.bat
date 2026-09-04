@echo off
cd /d "%~dp0"
echo Panel http://localhost:8080 adresinde aciliyor. Kapatmak icin bu pencereyi kapatin.
start "" http://localhost:8080
.venv\Scripts\python.exe -m bot.dashboard
pause
