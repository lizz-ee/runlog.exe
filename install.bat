@echo off
setlocal EnableExtensions DisableDelayedExpansion
set \"RUNLOG_INSTALL_DRY=\"
set \"RUNLOG_INSTALL_PAUSE=\"
:parse_arguments
if \"%~1\"==\"\" goto run_installer
if /i \"%~1\"==\"--dry-run\" (
    set \"RUNLOG_INSTALL_DRY=-DryRun\"
) else if /i \"%~1\"==\"--no-pause\" (
    set \"RUNLOG_INSTALL_PAUSE=-NoPause\"
) else if /i not \"%~1\"==\"--foreground\" (
    echo Supported options are --dry-run, --foreground, and --no-pause.
    exit /b 2
)
shift
goto parse_arguments
:run_installer
powershell.exe -NoProfile -ExecutionPolicy Bypass -File \"%~dp0frontend\\scripts\\install-windows.ps1\" %RUNLOG_INSTALL_DRY% %RUNLOG_INSTALL_PAUSE%
exit /b %errorlevel%
