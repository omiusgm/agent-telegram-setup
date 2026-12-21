@echo off
setlocal DisableDelayedExpansion
call "%~dp0windows\launch.cmd" paths
exit /b %errorlevel%
