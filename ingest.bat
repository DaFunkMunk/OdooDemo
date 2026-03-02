@echo off
setlocal

set "SCRIPT_DIR=%~dp0"
set "PACK=%~1"
set "FILE=%~2"
set "CONFIG=%SCRIPT_DIR%ingest.ini"
set "PY=%SCRIPT_DIR%ingest.py"
set "VENV_PY=%SCRIPT_DIR%.venv\Scripts\python.exe"

if "%PACK%"=="" (
  echo Usage: %~nx0 ^<pack^> ^<xlsx_file^>
  exit /b 1
)

if "%FILE%"=="" (
  echo Usage: %~nx0 ^<pack^> ^<xlsx_file^>
  exit /b 1
)

if not exist "%FILE%" (
  echo File not found: "%FILE%"
  exit /b 1
)

if not exist "%VENV_PY%" (
  echo Missing venv python: "%VENV_PY%"
  echo Create it with: py -3 -m venv .venv
  exit /b 1
)

"%VENV_PY%" "%PY%" --config "%CONFIG%" --pack "%PACK%" --file "%FILE%"
exit /b %errorlevel%