@echo off
setlocal
cd /d "%~dp0"
where uv >nul 2>nul
if errorlevel 1 (
  echo No fue posible iniciar Operator Experience. El entorno local no esta preparado.
  pause
  exit /b 1
)
uv run --quiet python scripts\start_operator_experience.py 2>nul
set "operator_exit=%errorlevel%"
if "%operator_exit%"=="2" (
  pause
  exit /b 0
)
if not "%operator_exit%"=="0" (
  echo No fue posible iniciar Operator Experience. Revisa la configuracion local o solicita soporte.
  pause
  exit /b 1
)
