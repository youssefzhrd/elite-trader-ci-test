@echo off
setlocal
cd /d "%~dp0"
set ELITE_LIVE_SESSION_SECONDS=180

echo.
echo ELITE TRADER v10 - LIVE MARKET DATA / PAPER EXECUTION TEST
echo ---------------------------------------------------------
echo Public Binance USD-M market data only. All fills are simulated.
echo No API keys are used. No real orders can be placed.
echo The test runs for about 3 minutes and prints a PnL report.
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo Python was not found. Install Python 3.12 or newer and try again.
  pause
  exit /b 1
)

python --version
python live_market_paper_session.py
set RESULT=%ERRORLEVEL%

echo.
if not "%RESULT%"=="0" (
  echo PAPER SESSION FAILED. Copy the complete error/report above for diagnosis.
) else (
  echo PAPER SESSION COMPLETED. Review the report above.
)
echo.
pause
exit /b %RESULT%
