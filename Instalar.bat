@echo off
title Instalar Descarga Masiva SAT
cd /d "%~dp0"
set PY=
where py >nul 2>nul && set PY=py -3
if not defined PY ( where python >nul 2>nul && set PY=python )
if not defined PY (
  echo No se encontro Python. Se intentara instalar con winget...
  winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
  echo.
  echo Cuando termine, CIERRA esta ventana y vuelve a abrir Instalar.bat
  pause
  exit /b
)
echo Preparando la app (solo la primera vez, tarda unos minutos)...
%PY% -m venv .venv || goto :error
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul
".venv\Scripts\python.exe" -m pip install satcfdi==26.11.1 keyring truststore || goto :error
echo.
echo LISTO. Ahora abre Iniciar.bat
pause
exit /b
:error
echo.
echo Hubo un error en la instalacion. Copia el texto de esta ventana y enviaselo a Claude.
pause
