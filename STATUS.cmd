@echo off
setlocal DisableDelayedExpansion
call "%~dp0windows\launch.cmd" status
exit /b %errorlevel%
