@echo off
setlocal DisableDelayedExpansion
call "%~dp0windows\launch.cmd" dot
exit /b %errorlevel%
