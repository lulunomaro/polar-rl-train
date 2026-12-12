@echo off
chcp 65001 >nul
setlocal
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
set "PY=F:\RMPOLAR-RL\toolchains\mod4v2_newton17\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
set "MOD4V4_BASE_ROOT=F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204"
echo [MOD4v4_R2S] Launching Full-DR + Random-Fallen Self-Rescue Playground...
"%PY%" "%ROOT%\code\play_mod4v4_r2s_wasd.py" --close-stale --course suite_rmul2027 --sensor-mode mid360_fusion --weights-dir "%ROOT%\deliverable" %*
endlocal
