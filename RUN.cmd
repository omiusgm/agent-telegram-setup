@echo off
setlocal DisableDelayedExpansion
call "%~dp0windows\launch.cmd" run
exit /b %errorlevel%
