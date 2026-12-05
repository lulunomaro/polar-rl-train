@echo off
chcp 65001 >nul
cd /d F:\RMPOLAR-RL\MOD4_REAL2SIM_20261205
"F:\RMPOLAR-RL\toolchains\mod4v2_newton17\Scripts\python.exe" "F:\RMPOLAR-RL\MOD4_REAL2SIM_20261205\code\play_mod4v3_full_lidar_nav_wasd.py" --close-stale %*
