@echo off
chcp 65001 >nul
setlocal DisableDelayedExpansion
set "EP_DIR=%~1"
set "LAST_FILE=%LOCALAPPDATA%\ext_collab_desk\last_episode_dir.txt"
set "LAST_DIR="
if defined EP_DIR goto :got_ep
if exist "%LAST_FILE%" set /p "LAST_DIR=" < "%LAST_FILE%"
if not defined LAST_DIR goto :ask_new
if not exist "%LAST_DIR%\." set "LAST_DIR="
if not defined LAST_DIR goto :ask_new
echo 上次单集目录: %LAST_DIR%
set /p "EP_DIR=直接按回车沿用上次目录，或拖入/输入新单集目录: "
if not defined EP_DIR set "EP_DIR=%LAST_DIR%"
goto :got_ep
:ask_new
set /p "EP_DIR=请拖入或输入单集目录（如 ...\中间文件\在制工作区\第01集），按回车: "
:got_ep
set "EP_DIR=%EP_DIR:"=%"
if not defined EP_DIR goto :failed
if not exist "%EP_DIR%\." goto :failed
set "ACCT=%~2"
if defined ACCT goto :check_acct
set "ACCT=main"
if "%~1"=="" set /p "ACCT=账号槽 main 或 alt（直接回车默认 main）: "
:check_acct
set "ACCT=%ACCT:"=%"
if /I "%ACCT%"=="main" goto :run
if /I "%ACCT%"=="alt" goto :run
goto :failed
:run
"%~dp0.venv\Scripts\python.exe" -X utf8 "%~dp0ext_bridge.py" desk --episode-dir "%EP_DIR%" --account "%ACCT%"
if errorlevel 1 goto :failed
exit /b 0
:failed
echo.
echo 交付台启动失败。请确认拖入的是具体单集目录（如 ...\中间文件\在制工作区\第01集），不要拖入 chrome_sidepanel。
pause
exit /b 1
