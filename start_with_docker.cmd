@echo off
setlocal

where docker >nul 2>nul
if errorlevel 1 (
  echo Docker no esta disponible en el PATH. Instale Docker Desktop y vuelva a intentar.
  pause
  exit /b 1
)

docker info >nul 2>nul
if errorlevel 1 (
  echo Docker Desktop no esta iniciado. Inicielo y espere a que el motor este listo.
  pause
  exit /b 1
)

echo Preparando Operator Experience...
docker compose up -d --build
if errorlevel 1 (
  echo No fue posible iniciar Operator Experience con Docker.
  pause
  exit /b 1
)

timeout /t 3 /nobreak >nul
start "" http://localhost:8765/audits/new

echo Operator Experience esta listo en http://localhost:8765/audits/new
echo Para detenerlo, ejecute: docker compose down
pause
