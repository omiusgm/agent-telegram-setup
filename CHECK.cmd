@echo off
setlocal DisableDelayedExpansion
call "%~dp0windows\launch.cmd" check
exit /b %errorlevel%
