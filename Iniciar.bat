@echo off
title Descarga Masiva SAT - no cierres esta ventana mientras descargas
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Primero abre Instalar.bat
  pause
  exit /b
)
".venv\Scripts\python.exe" app.py
pause
