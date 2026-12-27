@echo off
setlocal
set "SCRIPT=%~dp0bili2mp4.py"
where pyw >nul 2>&1
if not errorlevel 1 (
    start "" pyw -3 "%SCRIPT%"
    exit /b 0
)
where pythonw >nul 2>&1
if not errorlevel 1 (
    start "" pythonw "%SCRIPT%"
    exit /b 0
)
echo 未找到 Python 的窗口启动程序（pyw.exe 或 pythonw.exe）。
echo 请安装 Python 3，并确保启用 Tkinter。
pause
