@echo off
setlocal DisableDelayedExpansion
call "%~dp0windows\launch.cmd" setup
exit /b %errorlevel%
