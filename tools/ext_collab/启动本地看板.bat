@echo off
chcp 65001 >nul
setlocal DisableDelayedExpansion
set "PY_BIN=%~dp0.venv\Scripts\python.exe"
if not exist "%PY_BIN%" goto :no_venv
if "%~1"=="" (
    "%PY_BIN%" -X utf8 "%~dp0launch_board.py"
) else (
    "%PY_BIN%" -X utf8 "%~dp0launch_board.py" --episode-dir "%~1"
)
if errorlevel 1 goto :failed
exit /b 0
:no_venv
echo.
echo 未找到虚拟环境：%PY_BIN%
pause
exit /b 1
:failed
echo.
echo 本地看板启动失败，请查看上方提示并确认单集目录存在。
pause
exit /b 1
