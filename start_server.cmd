@echo off
setlocal enabledelayedexpansion

echo.
echo ============================================================
echo   GLORY2YAHPUB SERVER - STARTING VIA CMD LAUNCHER
echo ============================================================
echo.

cd /d "%~dp0"

if "%SECRET_KEY%"=="" (echo [ERROR] Define SECRET_KEY before launching. & exit /b 1)
set ADMIN_WHATSAPP=+50942882076
set ADMIN_PSEUDO=+50942882076
if "%ADMIN_PASSWORD%"=="" (echo [ERROR] Define ADMIN_PASSWORD before launching. & exit /b 1)
set FLASK_ENV=development

echo [INFO] Working directory: %cd%
echo [INFO] Environment variables set.
echo [INFO] Launching Flask app on http://localhost:8080 ...
echo.
echo ============================================================
echo   OPEN YOUR BROWSER TO: http://localhost:8080
echo ============================================================
echo.

py -3 -c "from app import create_app; create_app().run(host='0.0.0.0', port=8080, debug=False, use_reloader=False, threaded=True)"

endlocal
