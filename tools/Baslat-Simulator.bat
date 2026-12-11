@echo off
REM grblHAL Simulator + IP kopru baslatici (com0com gerektirmez)
REM Cift tiklayarak calistirabilirsiniz. Kapatmak icin bu pencerede Ctrl+C.
title grblHAL Sim IP Koprusu (127.0.0.1:8000)
cd /d "%~dp0.."
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0grbl-sim-bridge.ps1" -ListenPort 8000 -TcpPort 8001 %*
echo.
echo Kopru sonlandi. Kapatmak icin bir tusa basin.
pause >nul
