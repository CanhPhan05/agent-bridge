@echo off
title agent-bridge Multi-Machine Hub
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_hub.ps1" %*
pause
