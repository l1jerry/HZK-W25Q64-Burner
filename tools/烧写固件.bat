@echo off
setlocal
echo ==========================================
echo  烧写 STM32 固件 (Project.hex -> F103C8)
echo ==========================================
echo.
set "CLI=C:\Program Files (x86)\STMicroelectronics\STM32 ST-LINK Utility\ST-LINK Utility\ST-LINK_CLI.exe"
set "HEX=%~dp0..\fw\Objects\Project.hex"
if not exist "%CLI%" (
    echo [错误] 没找到 ST-LINK_CLI.exe，请先安装 STM32 ST-LINK Utility。
    pause
    exit /b 1
)
if not exist "%HEX%" (
    echo [错误] 没找到固件文件: %HEX%
    pause
    exit /b 1
)
echo 固件: %HEX%
echo 目标: STM32F103C8  (SWD, connect under reset)
echo.
"%CLI%" -c SWD UR -P "%HEX%" -V -Rst
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (
    echo [完成] 烧写并校验成功，板子已复位运行。
) else (
    echo [失败] 退出码 %RC%，请检查 ST-Link 是否插好、板子是否供电。
)
pause