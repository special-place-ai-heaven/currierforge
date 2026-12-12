@echo off
setlocal
if not defined CURRIERFORGE_WSL_DISTRO goto :unconfigured
if not defined CURRIERFORGE_WSL_LAUNCHER goto :unconfigured
if not defined CURRIERFORGE_SWITCH_ROOT goto :unconfigured
if not "%CURRIERFORGE_WSL_LAUNCHER:~0,1%"=="/" goto :unconfigured
set CURRIERFORGE_WSL_DISTRO | "%SystemRoot%\System32\findstr.exe" /r /x /c:"CURRIERFORGE_WSL_DISTRO=[A-Za-z0-9][A-Za-z0-9_.-]*" >nul || goto :unconfigured
set "WSLENV=BUS_DIR/u:CURRIERFORGE_SWITCH_ROOT/u:CURRIERFORGE_LEGACY_WINDOWS_ALIAS/u"
rem WSL interprets quotes around the distribution name literally.
wsl.exe -d %CURRIERFORGE_WSL_DISTRO% --exec "%CURRIERFORGE_WSL_LAUNCHER%" %*
exit /b %errorlevel%

:unconfigured
>&2 echo bus: set CURRIERFORGE_WSL_DISTRO, an absolute CURRIERFORGE_WSL_LAUNCHER, and CURRIERFORGE_SWITCH_ROOT
exit /b 1
