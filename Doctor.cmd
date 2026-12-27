@echo off
setlocal
where py >nul 2>nul
if errorlevel 1 (
    python "%~dp0packaging\install.py" --doctor %*
) else (
    py -3 "%~dp0packaging\install.py" --doctor %*
)
set "collab_exit=%errorlevel%"
pause
exit /b %collab_exit%
