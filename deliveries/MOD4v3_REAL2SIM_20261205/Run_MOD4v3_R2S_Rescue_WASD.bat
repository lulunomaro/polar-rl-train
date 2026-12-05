@echo off
cd /d "%~dp0"
set PYTHONDONTWRITEBYTECODE=1
set PY=F:\RMPOLAR-RL\toolchains\mod4v2_newton17\Scripts\python.exe
if exist "%PY%" (
    "%PY%" -B "%~dp0code\play_mod4v3_r2s_rescue_wasd.py" --close-stale %*
) else (
    python -B "%~dp0code\play_mod4v3_r2s_rescue_wasd.py" --close-stale %*
)
if errorlevel 1 pause
