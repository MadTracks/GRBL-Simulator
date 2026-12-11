@echo off
REM grblHAL Simulator + IP (TCP) kopru + canli 3D gorsellestirme (com0com gerektirmez!)
REM Cift tiklayarak calistirabilirsiniz. Kapatmak icin bu pencerede Ctrl+C.
title grblHAL Sim + 3D Gorsellestirme (IP 127.0.0.1:8000)

set "PY=python"
where python >nul 2>&1
if errorlevel 1 (
    where py >nul 2>&1
    if not errorlevel 1 set "PY=py"
)

set "LISTEN_PORT=8000"
set "SIM_PORT=8001"
set "TAP=8010"
set "WEB=8080"

echo [launcher] 3D Gorsellestirici web sunucusu baslatiliyor (http://localhost:%WEB%)...
start "grblHAL viz sunucusu" /min "%PY%" "%~dp0viz-server.py" --tap %TAP% --http %WEB%

echo [launcher] Tarayicida 3D gorsellestirici aciliyor...
start "" "http://localhost:%WEB%"

echo [launcher] IP Simulatör Koprusu baslatiliyor (127.0.0.1:%LISTEN_PORT%)...
echo.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0grbl-sim-bridge.ps1" -ListenPort %LISTEN_PORT% -TcpPort %SIM_PORT% -TapPort %TAP% %*

echo.
echo [launcher] Kopru sonlandi. Gorsellestirici sunucusu kapatiliyor...
taskkill /F /FI "WINDOWTITLE eq grblHAL viz sunucusu*" >nul 2>&1
echo Kapatmak icin bir tusa basin.
pause >nul
