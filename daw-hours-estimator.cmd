@echo off
where pythonw.exe >nul 2>nul
if not errorlevel 1 (
    start "" pythonw.exe -B "%~dp0gui.py"
    exit /b
)
where pyw.exe >nul 2>nul
if not errorlevel 1 (
    start "" pyw.exe -3 -B "%~dp0gui.py"
    exit /b
)
echo Python 3.12 or newer with Tkinter is required to open the Work Estimator.
pause
