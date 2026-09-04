@echo off
cd /d "%~dp0"
:loop
echo [%date% %time%] testnet modu baslatiliyor...
.venv\Scripts\python.exe -m bot.main --mode testnet
echo [%date% %time%] bot kapandi (kod %errorlevel%). 30 sn sonra yeniden baslatilacak. Durdurmak icin pencereyi kapatin.
timeout /t 30 >nul
goto loop
