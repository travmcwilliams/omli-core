@echo off
rem Double-click to install OMLi. Everything it needs is asked for as it goes.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Install-OMLi.ps1" %*
if errorlevel 1 pause
