@echo off
REM One-time setup on Windows: virtual env, packages, data download, preparation, model training.
cd /d "%~dp0"
python -m venv .venv || goto :err
call .venv\Scripts\activate.bat
python -m pip install --default-timeout=120 -r requirements.txt || goto :err
if not exist .env copy .env.example .env
python scripts\download_data.py || goto :err
python scripts\prepare_data.py || goto :err
python scripts\train_forecast.py || goto :err
echo.
echo Setup complete. Start with:  start.bat   (or start.bat --sim  without the ESP32)
goto :eof
:err
echo Setup failed - see the message above.
exit /b 1
