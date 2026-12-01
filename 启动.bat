@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
echo ============================================
echo   MT798x 刷机助手 - CMCC-A10
echo ============================================
echo.

set "PY=python"
py -3 --version >nul 2>&1
if not errorlevel 1 set "PY=py -3"

%PY% --version >nul 2>&1
if errorlevel 1 (
    echo [错误] 没有找到 Python。
    echo 请先安装 Python 3.9 或更高版本，安装时勾选 "Add Python to PATH"。
    echo 下载地址：https://www.python.org/downloads/
    pause
    exit /b 1
)

%PY% -c "import tkinter" >nul 2>&1
if errorlevel 1 (
    echo [错误] 当前 Python 没有 tkinter，图形界面起不来。
    echo 请用 python.org 的 Windows 安装包重新安装，并勾选 "tcl/tk and IDLE"。
    echo Microsoft Store 版一般自带；嵌入式/精简版 Python 不含 tkinter，不能直接用。
    pause
    exit /b 1
)

%PY% -c "import serial" >nul 2>&1
if errorlevel 1 (
    echo 正在安装依赖 pyserial ...
    %PY% -m pip --version >nul 2>&1
    if errorlevel 1 (
        echo 当前 Python 没有 pip，尝试 ensurepip ...
        %PY% -m ensurepip --upgrade
    )
    %PY% -m pip install --upgrade pip >nul 2>&1
    %PY% -m pip install pyserial
    if errorlevel 1 (
        echo 尝试安装到当前用户目录 ...
        %PY% -m pip install --user pyserial
    )
    if errorlevel 1 (
        echo [错误] pyserial 安装失败，请手动执行：python -m pip install pyserial
        pause
        exit /b 1
    )
)

%PY% -c "import paramiko" >nul 2>&1
if errorlevel 1 (
    echo 正在安装依赖 paramiko（系统内 SSH 直刷用）...
    %PY% -m pip install paramiko
    if errorlevel 1 (
        echo 尝试安装到当前用户目录 ...
        %PY% -m pip install --user paramiko
    )
    if errorlevel 1 (
        echo [提示] paramiko 安装失败，串口/网页刷机仍可用，只是 ③④ 不可用。
        echo 手动安装：python -m pip install paramiko
    )
)

%PY% flash_tool.py
if errorlevel 1 (
    echo.
    echo 程序异常退出，请把上面的错误信息截图。
    pause
)
