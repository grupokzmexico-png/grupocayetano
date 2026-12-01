@echo off
title Actualizar Descarga SAT
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Primero abre Instalar.bat
  pause
  exit /b
)
".venv\Scripts\python.exe" -m pip install --upgrade satcfdi==26.11.1 keyring truststore
echo.
echo LISTO. Cierra la ventana negra de la app si esta abierta y vuelve a abrir Iniciar.bat
pause
