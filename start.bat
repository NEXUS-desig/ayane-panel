@echo off
rem Ayane Panel launcher for Windows.
rem Usage: start.bat [--host HOST] [--port PORT] [--config PATH] [--data-dir DIR]
rem        start.bat --set-password [USER]
setlocal EnableExtensions
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 goto :try_py
python "%~dp0panel.py" %*
rem 9009 = "python" is only the Windows Store stub, not a real interpreter.
if "%errorlevel%"=="9009" goto :try_py
goto :after_run

:try_py
where py >nul 2>nul
if errorlevel 1 goto :no_python
py -3 "%~dp0panel.py" %*
goto :after_run

:no_python
echo [Ayane Panel] Python 3.9+ was not found on PATH.
echo Install Python from https://www.python.org/downloads/ and enable "Add python.exe to PATH".
pause
exit /b 1

:after_run
set "RC=%errorlevel%"
if not "%RC%"=="0" (
    echo.
    echo [Ayane Panel] panel.py exited with error code %RC%. See the messages above.
    pause
)
endlocal & exit /b %RC%
